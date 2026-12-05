from __future__ import annotations

from pipx.colors import BOLD
from pipx.constants import EXIT_CODE_INJECT_ERROR, EXIT_CODE_OK
from pipx.emojis import HAZARD, STARS

__lazy_modules__ = [
    "functools",
    "itertools",
    "packaging.utils",
    "pathlib",
    "pipx.backends",
    "pipx.backends.registry",
    "pipx.commands.common",
    "pipx.commands.transaction",
    "pipx.options",
    "pipx.package_specifier",
    "pipx.paths",
    "pipx.redact",
    "pipx.replay_constraints",
    "pipx.util",
    "pipx.venv",
    "pipx.wrap",
]

import logging
import os
import re
from dataclasses import dataclass, replace
from enum import StrEnum
from functools import partial
from itertools import chain
from pathlib import Path
from typing import TYPE_CHECKING, Final

from packaging.utils import canonicalize_name

from pipx.backends import UV
from pipx.backends.registry import assert_not_pip_under_uv
from pipx.commands.common import (
    get_expected_venv_resource_paths,
    package_name_from_spec,
    remove_stale_venv_resources,
    run_post_install_actions,
)
from pipx.commands.transaction import marked_unfinished, preserve_venv, runs_from_venv
from pipx.options import ExposureOptions, InjectOptions
from pipx.package_specifier import (
    add_extras,
    get_extras,
    preserve_editable_install,
    source_without_extras,
    with_recorded_index,
)
from pipx.paths import CTX
from pipx.redact import redact_url_credentials
from pipx.replay_constraints import pinned_constraints, verify_replayed_pins
from pipx.result import (
    OperationData,
    OperationError,
    OperationResult,
    OutputFormat,
    OutputLevel,
    OutputMessage,
    OutputStream,
    render_messages,
    render_result,
)
from pipx.util import InstalledNameMismatchError, PipxError
from pipx.venv import Venv
from pipx.wrap import pipx_wrap

if TYPE_CHECKING:
    from collections.abc import Iterable, Iterator, Mapping

    from pipx.options import BackendOptions
    from pipx.pipx_metadata_file import PackageInfo

_LOGGER: Final[logging.Logger] = logging.getLogger(__name__)


def inject(
    venv_dir: Path,
    package_specs: Iterable[str],
    requirement_files: Iterable[str],
    options: InjectOptions,
    *,
    replay_constraints: Path | None = None,
) -> OperationResult[InjectionData]:
    """Inject packages into an environment.

    :param venv_dir: the directory of the environment.
    :param package_specs: the package specs to inject.
    :param requirement_files: the requirement files whose packages are injected too.
    :param options: the options of the injection.
    :param replay_constraints: temporary version constraints for a pinned replay.
    :returns: the result of the injection.
    :raises PipxError: when a requirements file cannot be opened or decoded.
    """
    package_set: Final[set[str]] = set(package_specs)
    for filename in requirement_files:
        package_set.update(_parse_requirements(filename))
    packages: Final[list[str]] = sorted(package_set)

    if not packages:
        error: Final[str] = "No packages to inject; pass a package spec or --requirement."
        return _finish_inject(
            OperationResult(
                command=("inject",),
                data=InjectionData(packages=(), skipped=()),
                messages=(OutputMessage(text=error, stream=OutputStream.STDERR, level=OutputLevel.ERROR),),
                exit_code=EXIT_CODE_INJECT_ERROR,
                errors=(OperationError(code="package_inject_failed", message=error, environment=venv_dir.name),),
            ),
            emit_output=options.emit_output,
        )
    _LOGGER.info("Injecting packages: %r", [redact_url_credentials(package) for package in packages])

    dependency_options: Final[InjectOptions] = replace(
        options,
        include_apps=options.include_apps or options.include_dependencies or bool(options.include_resources_from),
        emit_output=False,
    )
    changed: Final[list[InjectionPackage]] = []
    errors: Final[list[OperationError]] = []
    messages: Final[list[OutputMessage]] = []
    skipped: Final[list[_InjectionSkip]] = []
    for dependency in packages:
        try:
            result: OperationResult[InjectionData] = inject_dep(
                venv_dir, None, dependency, dependency_options, replay_constraints=replay_constraints
            )
        except PipxError as error:
            errors.append(
                OperationError(
                    code="package_inject_failed",
                    message=error.raw_message,
                    environment=venv_dir.name,
                    package=redact_url_credentials(dependency),
                )
            )
            messages.append(OutputMessage(text=str(error), stream=OutputStream.STDERR, level=OutputLevel.ERROR))
            break
        changed.extend(result.data.packages)
        skipped.extend(result.data.skipped)
        messages.extend(result.messages)

    return _finish_inject(
        OperationResult(
            command=("inject",),
            data=InjectionData(packages=tuple(changed), skipped=tuple(skipped)),
            messages=tuple(messages),
            exit_code=EXIT_CODE_INJECT_ERROR if errors else EXIT_CODE_OK,
            errors=tuple(errors),
            succeeded=bool(changed or skipped),
        ),
        emit_output=options.emit_output,
    )


def _parse_requirements(filename: str) -> Iterator[str]:
    try:
        # The utf-8-sig decoder can discard a truncated byte order mark without reporting invalid UTF-8.
        with Path(filename).open(encoding="utf-8") as requirements:
            for line in chain((requirements.readline().removeprefix("\ufeff"),), requirements):
                if spec := _REQUIREMENT_COMMENT.sub("", line).strip():
                    yield spec
    except (OSError, UnicodeDecodeError) as error:
        msg = f"Cannot read requirements file {filename}: {error}"
        # Keep the full path intact in the JSON error.
        raise PipxError(msg, wrap_message=False) from error


def _finish_inject(
    result: OperationResult[InjectionData],
    *,
    emit_output: bool,
) -> OperationResult[InjectionData]:
    if not emit_output:
        return result
    if result.errors:
        render_messages(
            tuple(message for message in result.messages if message.level is OutputLevel.NORMAL),
            quiet=0,
        )
        raise PipxError(result.errors[0].message)
    render_result(result, output=OutputFormat.HUMAN, quiet=0)
    return result


@dataclass(frozen=True, slots=True, kw_only=True)
class InjectionData(OperationData):
    """Result data of the inject and uninject commands.

    :ivar packages: the injected, updated or removed packages.
    :ivar skipped: the packages that were skipped, with the reason.
    """

    packages: tuple[InjectionPackage, ...]
    skipped: tuple[_InjectionSkip, ...]


def inject_dep(  # ruff:ignore[too-many-arguments]  # replay controls cooldown inheritance and transient constraints
    venv_dir: Path,
    package_name: str | None,
    package_spec: str,
    options: InjectOptions,
    *,
    inherit_cooldown: bool = True,
    replay_constraints: Path | None = None,
) -> OperationResult[InjectionData]:
    """Inject one package into an environment.

    :param venv_dir: the directory of the environment.
    :param package_name: the name of the package, or None to use the spec.
    :param package_spec: the package spec to inject.
    :param options: the options of the injection.
    :param inherit_cooldown: whether to use the installed package's policy when no cooldown is supplied.
    :param replay_constraints: temporary version constraints for a pinned replay.
    :returns: the result of the injection.
    :raises PipxError: when the environment does not exist, has no pipx metadata or is locked.
    """
    _LOGGER.debug("Injecting package %s", redact_url_credentials(package_spec))

    venv: Final[Venv] = _open_injection_target(venv_dir, package_spec, options)
    cooldown_days: int | None = (
        venv.pipx_metadata.main_package.cooldown_days
        if inherit_cooldown and options.cooldown_days is None
        else options.cooldown_days
    )

    # the spec can be anything pip installs, such as a VCS URL or an archive, so only resolving it gives the name
    if package_name is None:
        package_name = package_name_from_spec(
            package_spec,
            os.fspath(venv.maintenance_python),
            pip_args=options.pip_args,
            verbose=options.verbose,
            backend=replace(options.backend, cli=venv.backend_name),
            cooldown_days=cooldown_days,
        )

    normalized_name: Final[str] = canonicalize_name(package_name)
    is_main_package: Final[bool] = normalized_name == canonicalize_name(venv.main_package_name)
    injections: Final[dict[str, PackageInfo]] = venv.pipx_metadata.injected_packages
    if not is_main_package and options.pinned is None and package_name not in injections:
        # A wheel can use its declared name where a requirement uses the normalized name.
        package_name = next((name for name in injections if canonicalize_name(name) == normalized_name), package_name)

    if (
        inherit_cooldown
        and options.cooldown_days is None
        and (recorded_package := venv.package_metadata.get(package_name)) is not None
    ):
        cooldown_days = recorded_package.cooldown_days

    # as at install: pip in a uv venv works for `pipx run` but breaks anyone reaching for the venv's missing pip
    assert_not_pip_under_uv(normalized_name, venv.backend_name)

    already_installed: Final[bool] = not options.force and venv.has_package(package_name)
    main_spec: Final[str | None] = (
        _main_spec_with_extras(venv, package_spec) if already_installed and is_main_package else None
    )
    if already_installed and main_spec is None and options.pinned is not True:
        _LOGGER.info("Package %s is already installed", package_name)
        return _finish_inject(
            OperationResult(
                command=("inject",),
                data=InjectionData(
                    packages=(),
                    skipped=(_InjectionSkip(environment=venv.name, package=package_name, reason="already-installed"),),
                ),
                messages=(
                    OutputMessage(
                        text=pipx_wrap(
                            f"""
                            {HAZARD} {package_name} is already installed in {venv.name!r}.
                            Not modifying existing installation in '{venv.root}'.
                            Pass '--force' to force installation.
                            """
                        )
                    ),
                ),
            ),
            emit_output=options.emit_output,
        )

    venv.validate_pip_cutoff(options.pip_args, cooldown_days)
    venv.check_upgrade_shared_libs(pip_args=options.pip_args, verbose=options.verbose)
    return _install_into(
        venv, package_name, main_spec or package_spec, replace(options, cooldown_days=cooldown_days), replay_constraints
    )


def _open_injection_target(venv_dir: Path, package_spec: str, options: InjectOptions) -> Venv:
    if not venv_dir.exists() or next(venv_dir.iterdir(), None) is None:
        msg = f"""
            Can't inject {redact_url_credentials(package_spec)!r} into nonexistent Virtual Environment
            {venv_dir.name!r}. Be sure to install the package first with 'pipx
            install {venv_dir.name}' before injecting into it.
            """
        raise PipxError(msg)

    venv: Final[Venv] = Venv(venv_dir, verbose=options.verbose, backend=options.backend)
    if not venv.package_metadata:
        msg = f"""
            Can't inject {redact_url_credentials(package_spec)!r} into Virtual Environment
            {venv.name!r}. {venv.name!r} has no internal pipx metadata, which
            pipx versions before 0.15.0.0 did not record. Uninstall and install
            {venv.name!r}, or run 'pipx reinstall-all', to fix it.
            """
        raise PipxError(msg)
    if (lock_file := venv.pipx_metadata.main_package.lock_file) is not None:
        msg = (
            f"Cannot inject into locked environment {venv.name}. "
            f"Update {lock_file} and run `pipx reinstall {venv.name}`."
        )
        raise PipxError(msg)
    return venv


def _main_spec_with_extras(venv: Venv, package_spec: str) -> str | None:
    # without --force only extras may change, so naming the package cannot swap the recorded path or URL for the index's
    if not (extras := get_extras(package_spec)) or (recorded := venv.pipx_metadata.main_package.package_or_url) is None:
        return None
    try:
        recorded_source: Final[str] = source_without_extras(recorded)
    except PipxError as error:
        msg = (
            f"The recorded source {redact_url_credentials(recorded)} of {venv.name!r} no longer exists. "
            f"Pass '--force' to install {redact_url_credentials(package_spec)!r} in its place."
        )
        raise PipxError(msg) from error
    name: Final[str] = canonicalize_name(venv.main_package_name)
    # NAME[extra] @ URL names the same source as a bare recorded URL
    if source_without_extras(package_spec) not in {name, recorded_source, f"{name} @ {recorded_source}"}:
        return None
    return add_extras(recorded, venv.main_package_name, extras)


@dataclass(frozen=True, slots=True, kw_only=True)
class _InjectionSkip:
    environment: str
    package: str
    reason: str


def _install_into(
    venv: Venv,
    package_name: str,
    package_spec: str,
    options: InjectOptions,
    replay_constraints: Path | None,
) -> OperationResult[InjectionData]:
    venv_dir: Final[Path] = venv.root
    is_main_package: Final[bool] = canonicalize_name(package_name) == canonicalize_name(venv.main_package_name)
    main_package: Final[PackageInfo] = venv.pipx_metadata.main_package
    pip_args: Final[list[str]] = (
        with_recorded_index(options.pip_args, main_package.pip_args, venv_dir, venv.backend_name)
        if is_main_package
        else options.pip_args
    )
    exposure: Final[ExposureOptions] = (
        main_package.exposure
        if is_main_package
        else ExposureOptions(
            include_apps=options.include_apps,
            include_dependencies=options.include_dependencies,
            include_resources_from=options.include_resources_from,
            suffix=venv.package_metadata[venv.main_package_name].exposure.suffix if options.with_suffix else "",
        )
    )
    # pip's --force-reinstall covers the whole resolution, so it also refetches the main package by name from this
    # package's index when this package depends on it; uv can limit the reinstall to this package
    reinstall_args: Final[list[str] | None] = (
        (["--reinstall-package", package_name] if venv.backend_name == UV else ["--force-reinstall"])
        if options.force and options.force_reinstall and venv.has_package(package_name)
        else None
    )
    previous_resource_paths: Final[set[Path]] = get_expected_venv_resource_paths(venv, CTX.bin_dir, CTX.man_dir)
    was_exposed: Final[bool] = (
        venv.pipx_metadata.exposure_enabled
        and (recorded := venv.package_metadata.get(package_name)) is not None
        and recorded.exposure.include_apps
    )
    messages: Final[list[OutputMessage]] = []
    # like install, a package without the apps --include-apps asked for leaves the venv as it was
    with (
        preserve_venv(
            venv_dir,
            enabled=was_exposed
            or exposure.include_apps
            or bool(exposure.include_resources_from)
            or runs_from_venv(venv_dir),
        ),
        marked_unfinished(venv_dir),
    ):
        install = partial(
            venv.install_package,
            package_or_url=package_spec,
            pip_args=pip_args,
            replay_constraints=replay_constraints,
            install_only_pip_args=reinstall_args,
            exposure=exposure,
            is_main_package=is_main_package,
            pinned=main_package.pinned if is_main_package else options.pinned,
            cooldown_days=options.cooldown_days,
        )
        try:
            install(package_name)
        except InstalledNameMismatchError as error:
            # the spec built under another name than the one pipx resolved, so record the package the venv now holds
            install(error.installed_name)
            package_name = error.installed_name
        if exposure.include_apps:
            messages.extend(
                run_post_install_actions(
                    venv,
                    package_name,
                    CTX.bin_dir,
                    CTX.man_dir,
                    venv_dir,
                    force=options.force,
                    previous_resource_paths=previous_resource_paths,
                ),
            )
        elif was_exposed:
            remove_stale_venv_resources(previous_resource_paths, venv, CTX.bin_dir, CTX.man_dir)

    if is_main_package:
        messages.append(OutputMessage(text=f"  updated package {BOLD(package_name)} in venv {BOLD(venv.name)}"))
    else:
        messages.append(OutputMessage(text=f"  injected package {BOLD(package_name)} into venv {BOLD(venv.name)}"))
    messages.append(OutputMessage(text=f"done! {STARS}", stream=OutputStream.STDERR))
    package: Final[PackageInfo] = venv.package_metadata[package_name]
    return _finish_inject(
        OperationResult(
            command=("inject",),
            data=InjectionData(
                packages=(
                    InjectionPackage(
                        environment=venv.name,
                        package=f"{package.package}{package.exposure.suffix}",
                        version=package.package_version,
                        status=InjectionStatus.UPDATED if is_main_package else InjectionStatus.INJECTED,
                        location=str(venv.root),
                    ),
                ),
                skipped=(),
            ),
            messages=tuple(messages),
        ),
        emit_output=options.emit_output,
    )


@dataclass(frozen=True, slots=True, kw_only=True)
class InjectionPackage:
    """A package that was injected, updated or removed in an environment.

    :param environment: the environment the package was injected into.
    :param package: the name of the package.
    :param version: the version of the package.
    :param status: what happened to the package.
    :param location: the path of the package in the environment.
    """

    environment: str
    package: str
    version: str
    status: InjectionStatus
    location: str


class InjectionStatus(StrEnum):
    """Outcome of injecting a package.

    :cvar INJECTED: the package was injected.
    :cvar UNINJECTED: the package was removed.
    :cvar UPDATED: the package was already injected and was updated.
    """

    INJECTED = "injected"
    UNINJECTED = "uninjected"
    UPDATED = "updated"


_REQUIREMENT_COMMENT: Final[re.Pattern[str]] = re.compile(r"(^|\s+)#.*$")


@dataclass(frozen=True, slots=True, kw_only=True)
class ReinjectOptions:
    """Options for replaying recorded injected packages into a rebuilt environment.

    :param main_suffix: the suffix recorded on the main package before the rebuild.
    :param backend: the backend used to install the injected packages.
    :param verbose: whether to print verbose output.
    :param venv_name: the display name of the environment for error reporting, or None to use the directory name.
    :param requested_cooldown: the cooldown requested by the current command for unpinned packages, or None.
    """

    main_suffix: str
    backend: BackendOptions
    verbose: bool
    venv_name: str | None = None
    requested_cooldown: int | None = None


def repair_recorded_pip_args(venv: Venv, package: PackageInfo, given: list[str]) -> list[str]:
    """Combine command pip arguments with a recorded package's trusted index and editable flags.

    :param venv: the environment that recorded the package.
    :param package: the recorded package metadata.
    :param given: pip arguments passed to the current command.
    :returns: the pip arguments to replay for the package.
    """
    pip_args: Final[list[str]] = with_recorded_index(given, package.pip_args, venv.root, venv.backend_name)
    return preserve_editable_install(pip_args, package.pip_args, package.package, package_spec=package.package_or_url)


def reinject_packages(
    venv_dir: Path,
    injected_packages: Mapping[str, PackageInfo],
    injected_pip_args: Mapping[str, list[str]],
    options: ReinjectOptions,
) -> list[OutputMessage]:
    """Replay recorded injected packages into a rebuilt environment.

    :param venv_dir: the directory of the rebuilt environment.
    :param injected_packages: the injected package records captured before the rebuild.
    :param injected_pip_args: the validated pip arguments for each injected package.
    :param options: options controlling how the injected packages are replayed.
    :returns: output messages from the replayed injections.
    :raises PipxError: when a recorded package spec is missing or a replayed pin or main version changes.
    """
    messages: Final[list[OutputMessage]] = []
    replayed: Final[list[PackageInfo]] = []
    display_name: Final[str] = options.venv_name or venv_dir.name
    for injected_name, injected_package in injected_packages.items():
        cooldown: Final[int | None] = (
            options.requested_cooldown
            if options.requested_cooldown is not None and not injected_package.pinned
            else injected_package.cooldown_days
        )
        with pinned_constraints((*replayed, injected_package)) as replay_constraints:
            injected: Final[OperationResult[InjectionData]] = inject_dep(
                venv_dir,
                injected_name,
                _require_injected_url(injected_package, display_name),
                InjectOptions(
                    pip_args=injected_pip_args[injected_name],
                    verbose=options.verbose,
                    include_apps=injected_package.exposure.include_apps,
                    include_dependencies=injected_package.exposure.include_dependencies,
                    include_resources_from=injected_package.exposure.include_resources_from,
                    force=True,
                    # the venv was just rebuilt, and --force-reinstall would also refetch the main package by name
                    # from the injected package's index when the injected package depends on it
                    force_reinstall=False,
                    with_suffix=injected_package.exposure.suffix == options.main_suffix,
                    backend=options.backend,
                    cooldown_days=cooldown,
                    pinned=injected_package.pinned,
                    emit_output=False,
                ),
                inherit_cooldown=False,
                replay_constraints=replay_constraints,
            )
        messages.extend(injected.messages)
        replayed.append(injected_package)
    if any(package.pinned for package in injected_packages.values()):
        rebuilt: Final[Venv] = Venv(venv_dir, verbose=options.verbose, backend=options.backend)
        verify_rebuilt_main_version(rebuilt)
        verify_replayed_pins(rebuilt, injected_packages.values())
    return messages


def _require_injected_url(injected_package: PackageInfo, venv_name: str) -> str:
    # the record types package_or_url as optional, though rebuild metadata always carries it
    if injected_package.package_or_url is None:
        msg: Final[str] = (
            f"Internal Error injecting package {redact_url_credentials(str(injected_package))} into {venv_name}"
        )
        raise PipxError(msg)
    return injected_package.package_or_url


def verify_rebuilt_main_version(venv: Venv) -> None:
    """Ensure replaying injected packages did not alter the main package's installed version.

    :param venv: the rebuilt environment to inspect.
    :raises PipxError: when the installed version of the main package no longer matches its recorded version.
    """
    expected: Final[str | None] = venv.pipx_metadata.main_package.package_version
    actual: Final[str | None] = venv.get_venv_metadata_for_package(venv.main_package_name, set()).package_version
    if actual != expected:
        msg = f"Reinjecting packages changed {venv.main_package_name} from {expected} to {actual}."
        raise PipxError(msg)


__all__ = [
    "InjectionData",
    "InjectionPackage",
    "InjectionStatus",
    "ReinjectOptions",
    "inject",
    "inject_dep",
    "reinject_packages",
    "repair_recorded_pip_args",
    "verify_rebuilt_main_version",
]
