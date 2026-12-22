from __future__ import annotations

from pipx.colors import BOLD
from pipx.constants import EXIT_CODE_INJECT_ERROR, EXIT_CODE_OK
from pipx.emojis import HAZARD, STARS

__lazy_modules__ = [
    "contextlib",
    "functools",
    "io",
    "itertools",
    "packaging.requirements",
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
    "pipx.script",
    "pipx.util",
    "pipx.venv",
    "pipx.wrap",
    "urllib.parse",
]

import logging
import os
import re
from contextlib import ExitStack
from dataclasses import dataclass, replace
from enum import StrEnum
from functools import partial
from io import TextIOWrapper
from itertools import chain
from pathlib import Path
from typing import TYPE_CHECKING, Final
from urllib.parse import unquote, urlsplit

from packaging.requirements import InvalidRequirement, Requirement
from packaging.utils import InvalidWheelFilename, canonicalize_name, parse_wheel_filename

from pipx.backends import PIP, UV
from pipx.backends.registry import assert_not_pip_under_uv
from pipx.commands.common import (
    get_expected_venv_resource_paths,
    package_name_from_spec,
    remove_stale_venv_resources,
    run_post_install_actions,
)
from pipx.commands.transaction import marked_unfinished, preserve_venv
from pipx.options import ExposureOptions
from pipx.package_specifier import (
    absolute_path_pip_args,
    absolute_pip_index_paths,
    add_extras,
    extract_index_options,
    get_extras,
    local_project_name,
    source_without_extras,
    uv_local_project,
    valid_pypi_name,
    validate_recorded_source,
    with_recorded_index,
)
from pipx.paths import CTX
from pipx.redact import redact_url_credentials
from pipx.replay_constraints import (
    ReplaySource,
    bind_replay_sources,
    finish_injection_operand,
    verify_injection_dependencies,
)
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
from pipx.script import script_name_from_spec
from pipx.util import InstalledNameMismatchError, PipxError
from pipx.venv import Venv
from pipx.wrap import unwrapped

if TYPE_CHECKING:
    from collections.abc import Iterable, Iterator

    from pipx.options import InjectOptions
    from pipx.pipx_metadata_file import PackageInfo

_LOGGER: Final[logging.Logger] = logging.getLogger(__name__)


def inject(  # ruff:ignore[too-many-parameters]  # the caller controls replay constraints and final validation
    venv_dir: Path,
    package_specs: Iterable[str],
    requirement_files: Iterable[str],
    options: InjectOptions,
    *,
    replay_constraints: Path | None = None,
    replay: bool = False,
) -> OperationResult[InjectionData]:
    """Inject packages into an environment.

    :param venv_dir: the directory of the environment.
    :param package_specs: the package specs to inject.
    :param requirement_files: the requirement files whose packages are injected too.
    :param options: the options of the injection.
    :param replay_constraints: temporary version constraints for a pinned replay.
    :param replay: restore the injection before the enclosing rebuild validates dependencies.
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
    with ExitStack() as contexts:
        batch = _InjectionBatch(packages, contexts) if len(packages) > 1 else None
        for dependency in packages:
            try:
                result: OperationResult[InjectionData] = inject_dep(
                    venv_dir,
                    None,
                    dependency,
                    dependency_options,
                    replay_constraints=replay_constraints,
                    replay=replay,
                    batch=batch,
                )
            except PipxError as error:
                failed = batch.preparing if batch is not None and batch.preparing is not None else dependency
                errors.append(
                    OperationError(
                        code="package_inject_failed",
                        message=error.raw_message,
                        environment=venv_dir.name,
                        package=redact_url_credentials(failed),
                        backend_output=error.backend_output,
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
        with Path(filename).open("rb") as stream:
            # A pipe may return just one byte. Neither UTF-16 marker can start a valid UTF-8 sequence.
            encoding = "utf-16" if stream.peek(1).startswith((b"\xff", b"\xfe")) else "utf-8"
            # The utf-8-sig decoder can discard a truncated byte order mark without reporting invalid UTF-8.
            with TextIOWrapper(stream, encoding=encoding) as requirements:
                for line in chain((requirements.readline().removeprefix("\ufeff"),), requirements):
                    if spec := _REQUIREMENT_COMMENT.sub("", line).strip():
                        yield spec
    except (OSError, UnicodeError) as error:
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
        raise result.errors[0].to_error()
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


class _InjectionBatch:
    def __init__(self, packages: list[str], contexts: ExitStack) -> None:
        self._packages = packages
        self._contexts = contexts
        self._existing: set[str] = set()
        self._names: dict[str, str] = {}
        self._invalid: dict[str, PipxError] = {}
        self.preparing: str | None = None

    def name_for(self, venv: Venv, spec: str, options: InjectOptions) -> str | None:
        if self._packages:
            self._prepare(venv, options)
        if error := self._invalid.get(spec):
            raise error
        return self._names.get(spec)

    def _prepare(self, venv: Venv, options: InjectOptions) -> None:
        self._existing = venv.installed_distribution_names(include_shared=False)
        valid: list[str] = []
        for spec in self._packages:
            try:
                source_without_extras(spec)
            except PipxError as error:
                # Report this operand in order while binding the sources of all the others.
                self._invalid[spec] = error
                continue
            valid.append(spec)
        self._packages = []
        if len(valid) <= 1:
            return
        for spec in valid:
            self.preparing = spec
            self._names[spec] = self._name(spec)
        self.preparing = None
        main_name: Final[str] = canonicalize_name(venv.main_package_name)
        if (
            not options.force
            and options.pinned is not True
            and all(
                canonicalize_name(name) in self._existing
                and not (canonicalize_name(name) == main_name and get_extras(spec))
                for spec, name in self._names.items()
            )
        ):
            return
        sources: Final[dict[str, ReplaySource]] = {}
        recorded: Final[dict[str, PackageInfo]] = {
            canonicalize_name(key): package for key, package in venv.package_metadata.items()
        }
        for spec, name in self._names.items():
            self.preparing = spec
            normalized: Final[str] = canonicalize_name(name)
            source = self._source(venv, normalized, spec, options, recorded.get(normalized))
            if sources.setdefault(normalized, source).spec != source.spec:
                msg = f"Cannot inject multiple sources or versions of {normalized} into one environment."
                raise PipxError(msg)
        self.preparing = None
        keep_installed = frozenset(self._existing.intersection(sources)) if not options.force else frozenset()
        self._contexts.enter_context(
            bind_replay_sources(venv.root, sources.values(), None, keep_installed=keep_installed)
        )

    @staticmethod
    def _name(spec: str) -> str:
        if (
            name := script_name_from_spec(spec, ())
            or valid_pypi_name(spec)
            or _direct_reference_name(spec)
            or local_project_name(spec)
        ):
            return name
        url = urlsplit(spec)
        if url.scheme in {"https", "http", "file"} and uv_local_project(spec, Path.cwd()) is None:
            try:
                return parse_wheel_filename(Path(unquote(url.path)).name)[0]
            except InvalidWheelFilename:
                pass
        msg = f"To inject {redact_url_credentials(spec)!r} with other packages, use 'name @ URL'."
        raise PipxError(msg)

    def _source(
        self, venv: Venv, name: str, spec: str, options: InjectOptions, record: PackageInfo | None
    ) -> ReplaySource:
        if not options.force and not self.new_package(name):
            if record is None or record.package_or_url is None:
                msg = f"{name} is already installed without a recorded source. Inject it separately or pass --force."
                raise PipxError(msg)
            validate_recorded_source(record.package_or_url, venv.root)
            return ReplaySource(
                name,
                record.package_or_url,
                with_recorded_index([], record.pip_args, venv.root, venv.backend_name),
                record.cooldown_days,
                record,
                tuple(record.expected_apps),
            )
        main: Final[PackageInfo] = venv.pipx_metadata.main_package
        cooldown = (record or main).cooldown_days if options.cooldown_days is None else options.cooldown_days
        pip_args: Final[list[str]] = (
            with_recorded_index(options.pip_args, main.pip_args, venv.root, venv.backend_name)
            if name == canonicalize_name(venv.main_package_name)
            else options.pip_args
        )
        return ReplaySource(name, source_without_extras(spec), pip_args, cooldown)

    def new_package(self, name: str) -> bool:
        return name not in self._existing


def _direct_reference_name(package_spec: str) -> str | None:
    try:
        requirement: Final[Requirement] = Requirement(package_spec)
    except InvalidRequirement:
        return None
    return requirement.name if requirement.url else None


def inject_dep(  # ruff:ignore[too-many-parameters]  # replay controls cooldown inheritance and transient constraints
    venv_dir: Path,
    package_name: str | None,
    package_spec: str,
    options: InjectOptions,
    *,
    inherit_cooldown: bool = True,
    replay_constraints: Path | None = None,
    replay: bool = False,
    batch: _InjectionBatch | None = None,
) -> OperationResult[InjectionData]:
    """Inject one package into an environment.

    :param venv_dir: the directory of the environment.
    :param package_name: the name of the package, or None to use the spec.
    :param package_spec: the package spec to inject.
    :param options: the options of the injection.
    :param inherit_cooldown: whether to use the installed package's policy when no cooldown is supplied.
    :param replay_constraints: temporary version constraints for a pinned replay.
    :param replay: restore the injection before the enclosing rebuild validates dependencies.
    :param batch: the package selections in a multi-package injection.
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

    if batch is not None:
        package_name = batch.name_for(venv, package_spec, options)
    probe_pip_args: list[str] | None = None
    if package_name is None:
        package_name, probe_pip_args = _resolve_injection_source(venv, package_spec, options, cooldown_days)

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

    refresh_source: Final[bool] = replay or (batch is not None and batch.new_package(normalized_name))
    already_installed: Final[bool] = not (options.force or refresh_source) and venv.has_package(package_name)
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
                        text=unwrapped(
                            f"""
                            {HAZARD} {package_name} is already installed in {venv.name!r}.
                            Not modifying existing installation in '{venv.root}'.
                            Pass '--force' to force installation.
                            """
                        ),
                        wrap_indent="",
                    ),
                ),
            ),
            emit_output=options.emit_output,
        )

    if is_main_package:
        options = replace(
            options,
            pip_args=(
                with_recorded_index(
                    options.pip_args, venv.pipx_metadata.main_package.pip_args, venv.root, venv.backend_name
                )
                if probe_pip_args is None
                else probe_pip_args
            ),
        )
    venv.validate_pip_cutoff(options.pip_args, cooldown_days)
    venv.check_upgrade_shared_libs(pip_args=options.pip_args, verbose=options.verbose)
    return _install_into(
        venv,
        package_name,
        main_spec or package_spec,
        replace(options, cooldown_days=cooldown_days),
        replay_constraints,
        replay=replay,
        refresh_source=refresh_source,
    )


def _open_injection_target(venv_dir: Path, package_spec: str, options: InjectOptions) -> Venv:
    if not venv_dir.is_dir() or next(venv_dir.iterdir(), None) is None:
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
            {venv.name!r} with its original source and options.
            """
        raise PipxError(msg)
    if (lock_file := venv.pipx_metadata.main_package.lock_file) is not None:
        msg = (
            f"Cannot inject into locked environment {venv.name}. "
            f"Update {lock_file} and run `pipx reinstall {venv.name}`."
        )
        raise PipxError(msg)
    return venv


def _resolve_injection_source(
    venv: Venv, package_spec: str, options: InjectOptions, cooldown_days: int | None
) -> tuple[str, list[str] | None]:
    if options.force and (declared_name := _direct_reference_name(package_spec)) is not None:
        return declared_name, None
    probe_pip_args: Final[list[str] | None] = (
        _opaque_source_args(venv, options.pip_args)
        if options.force and not (valid_pypi_name(package_spec) or local_project_name(package_spec))
        else None
    )
    return (
        package_name_from_spec(
            package_spec,
            os.fspath(venv.maintenance_python),
            pip_args=options.pip_args if probe_pip_args is None else probe_pip_args,
            verbose=options.verbose,
            backend=replace(options.backend, cli=venv.backend_name),
            cooldown_days=cooldown_days,
        ),
        probe_pip_args,
    )


def _opaque_source_args(venv: Venv, pip_args: list[str]) -> list[str]:
    # The build that identifies a direct source may turn out to be replacing the main package.
    backend: Final[str] = venv.backend_name
    recorded: Final[list[str]] = extract_index_options(venv.pipx_metadata.main_package.pip_args, backend=backend)
    options: Final[list[str]] = with_recorded_index(
        absolute_path_pip_args(pip_args, Path.cwd()), recorded, venv.root, backend
    )
    return absolute_pip_index_paths(options, venv.root) if backend == PIP else options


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
    validate_recorded_source(recorded, venv.root)
    return add_extras(recorded, venv.main_package_name, extras)


@dataclass(frozen=True, slots=True, kw_only=True)
class _InjectionSkip:
    environment: str
    package: str
    reason: str


def _install_into(  # ruff:ignore[too-many-parameters]  # replay defers validation until all injections finish
    venv: Venv,
    package_name: str,
    package_spec: str,
    options: InjectOptions,
    replay_constraints: Path | None,
    *,
    replay: bool,
    refresh_source: bool,
) -> OperationResult[InjectionData]:
    venv_dir: Final[Path] = venv.root
    is_main_package: Final[bool] = canonicalize_name(package_name) == canonicalize_name(venv.main_package_name)
    main_package: Final[PackageInfo] = venv.pipx_metadata.main_package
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
    reinstall: Final[bool] = refresh_source or (options.force and options.force_reinstall)
    reinstall_args: Final[list[str] | None] = (
        (["--reinstall-package", package_name] if venv.backend_name == UV else ["--force-reinstall"])
        if reinstall and venv.has_package(package_name)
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
        preserve_venv(venv_dir, enabled=True),
        marked_unfinished(venv_dir),
    ):
        install = partial(
            venv.install_package,
            package_or_url=package_spec,
            pip_args=options.pip_args,
            replay_constraints=replay_constraints,
            install_only_pip_args=reinstall_args,
            exposure=exposure,
            is_main_package=is_main_package,
            injection=True,
            pinned=main_package.pinned if is_main_package else options.pinned,
            cooldown_days=options.cooldown_days,
        )
        try:
            install(package_name)
        except InstalledNameMismatchError as error:
            # the spec built under another name than the one pipx resolved, so record the package the venv now holds
            install(error.installed_name)
            package_name = error.installed_name
        if not replay:
            verify_injection_dependencies(venv)
            finish_injection_operand(venv, package_name)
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


__all__ = [
    "InjectionData",
    "InjectionPackage",
    "InjectionStatus",
    "inject",
    "inject_dep",
]
