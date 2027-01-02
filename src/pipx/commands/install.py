from __future__ import annotations

from pipx.constants import EXIT_CODE_OK, ExitCode
from pipx.emojis import HAZARD, SLEEP

__lazy_modules__ = [
    "functools",
    "json",
    "packaging.utils",
    "pipx.backends",
    "pipx.commands.common",
    "pipx.commands.inject",
    "pipx.commands.transaction",
    "pipx.fanout",
    "pipx.interpreter",
    "pipx.options",
    "pipx.package_specifier",
    "pipx.paths",
    "pipx.pipx_metadata_file",
    "pipx.redact",
    "pipx.replay_constraints",
    "pipx.requires_python",
    "pipx.script",
    "pipx.util",
    "pipx.venv",
    "pipx.wrap",
]

import json
import logging
import re
import sys
from contextlib import ExitStack, contextmanager, nullcontext
from dataclasses import dataclass, replace
from functools import partial
from typing import TYPE_CHECKING, Final, NamedTuple

from packaging.utils import canonicalize_name

from pipx.backends import PIP
from pipx.commands.common import (
    defer_post_install_actions,
    expose_package_resources,
    expose_shared_resources_in_order,
    force_replaces_only,
    get_expected_venv_resource_paths,
    locked_package_message,
    package_name_from_spec,
    remove_stale_venv_resources,
    run_post_install_actions,
    validate_expected_apps,
    validate_suffix,
)
from pipx.commands.inject import inject_dep
from pipx.commands.transaction import VenvBackup, marked_unfinished, preserve_venv, recover_reinstall
from pipx.fanout import fan_out, locked_in_order
from pipx.interpreter import get_default_python, recordable_interpreter
from pipx.options import (
    BackendOptions,
    CooldownOptions,
    EnvironmentOptions,
    ExistingOptions,
    ExposureOptions,
    InjectOptions,
    InstallOptions,
    RecordOptions,
    ReinstallOptions,
)
from pipx.package_specifier import (
    assert_single_pip_cutoff,
    changeable_by_others,
    drop_main_editable,
    extract_index_options,
    kept_recorded_pip_args,
    package_spec_satisfied,
    resolve_local_path,
    translate_pip_args,
    trusted_recorded_pip_args,
    trusted_recorded_preinstall_packages,
    validate_recorded_source,
    with_recorded_index,
    would_replace_direct_source,
)
from pipx.paths import CTX
from pipx.pipx_metadata_file import PackageInfo, PipxMetadata, load_spec_file
from pipx.redact import redact_url_credentials
from pipx.replay_constraints import (
    ReplaySource,
    add_replay_constraints,
    bind_replay_sources,
    pinned_constraints,
    prepare_replay_sources,
    preserve_injection_sources,
    publish_pinned_snapshot,
    verify_injection_dependencies,
    verify_replayed_pins,
)
from pipx.requires_python import IncompatiblePythonError, interpreter_for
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
from pipx.script import script_name_from_spec, validate_script_install
from pipx.util import PipxError, get_venv_paths, mkdir_managed
from pipx.venv import Venv, VenvContainer
from pipx.wrap import escape_control_chars, pipx_wrap, unwrapped

if TYPE_CHECKING:
    from collections.abc import Generator, Iterator, Sequence
    from contextlib import AbstractContextManager
    from pathlib import Path

    from filelock import BaseFileLock
    from packaging.specifiers import SpecifierSet

    from pipx.commands.reinstall import RebuildPublication
    from pipx.venv_inspect import VenvMetadata

_LOGGER: Final[logging.Logger] = logging.getLogger(__name__)
_PYLOCK_NAME: Final[re.Pattern[str]] = re.compile(r"pylock(?:\.[^.]+)?\.toml")


def install_all(spec_metadata_file: Path, options: InstallOptions) -> ExitCode:
    """Install every package listed in a metadata file, one environment per package.

    :param spec_metadata_file: the metadata file listing the environments.
    :param options: the options of the installation.
    :returns: the exit code.
    :raises PipxError: when an entry is malformed or a package fails to install.
    """
    venvs_metadata: Final[list[PipxMetadata]] = []
    malformed: PipxError | None = None
    try:
        for venv_metadata in _extract_venv_metadata(spec_metadata_file):
            venvs_metadata.append(venv_metadata)
    except PipxError as error:
        # a one-by-one install reached a malformed entry only after the entries before it; install those first
        if not venvs_metadata:
            raise
        malformed = error
    venv_container: Final[VenvContainer] = VenvContainer(CTX.venvs)
    with expose_shared_resources_in_order(venvs_metadata, options.local_bin_dir, options.local_man_dir):
        outcomes: Final[list[tuple[str, bool]]] = fan_out(
            [partial(_install_spec_venv, venv_container, venv_metadata, options) for venv_metadata in venvs_metadata],
            sequential=options.verbose,
        )
    if malformed is not None:
        raise malformed
    if not any(succeeded for _, succeeded in outcomes):
        print(  # ruff:ignore[print]  # user-facing CLI output
            f"No packages installed after running 'pipx install-all {spec_metadata_file}' {SLEEP}"
        )
    if failed := [environment for environment, succeeded in outcomes if not succeeded]:
        msg = f"The following package(s) failed to install: {', '.join(failed)}"
        raise PipxError(msg)
    return EXIT_CODE_OK


def _extract_venv_metadata(spec_metadata_file: Path) -> Iterator[PipxMetadata]:
    try:
        spec = load_spec_file(spec_metadata_file)
    except OSError as exc:
        msg = f"Unable to read the spec metadata file {spec_metadata_file}: {exc.strerror}"
        raise PipxError(msg) from exc
    except (json.decoder.JSONDecodeError, UnicodeDecodeError) as exc:
        msg = f"The spec metadata file {spec_metadata_file} is not valid JSON."
        raise PipxError(msg) from exc

    if not isinstance(spec, dict) or not isinstance(venvs_metadata_dict := spec.get("venvs", {}), dict):
        msg = f"The spec metadata file {spec_metadata_file} is invalid."
        raise PipxError(msg)
    if not venvs_metadata_dict:
        msg = f"No packages found in the spec metadata file {spec_metadata_file}."
        raise PipxError(msg)

    for package_path_name, entry in venvs_metadata_dict.items():
        venv_metadata = PipxMetadata(CTX.venvs.joinpath(package_path_name), read=False)
        try:
            venv_metadata.from_dict(entry["metadata"], from_snapshot=True)
        except KeyError as exc:
            msg = f"Entry {package_path_name!r} in the spec metadata file {spec_metadata_file} is missing {exc}."
            raise PipxError(msg) from exc
        except (AttributeError, TypeError) as exc:
            msg = f"Entry {package_path_name!r} in the spec metadata file {spec_metadata_file} is malformed: {exc}"
            raise PipxError(msg) from exc
        yield venv_metadata


def _install_spec_venv(
    venv_container: VenvContainer, venv_metadata: PipxMetadata, options: InstallOptions
) -> tuple[str, bool]:
    main_package: Final[PackageInfo] = venv_metadata.main_package
    package_name: Final[str] = f"{main_package.package}{main_package.exposure.suffix}"
    venv_dir: Final[Path] = venv_container.get_venv_dir(package_name)
    packages: Final[list[PackageInfo]] = [main_package, *venv_metadata.injected_packages.values()]
    try:  # ruff:ignore[too-many-statements-in-try-clause]  # report setup and installer failures for this snapshot entry
        package_pip_args: Final[list[list[str]]] = _snapshot_pip_args(venv_metadata, packages, venv_dir, options)
        with (
            locked_in_order(venv_container.venv_lock(venv_dir)) as venv_lock,
            pinned_constraints((main_package,) if main_package.lock_file is None else ()) as main_constraints,
            ExitStack() as replay,
        ):
            _reject_non_directory_store_entry(venv_dir, package_name)
            deferred_messages = replay.enter_context(
                publish_pinned_snapshot(
                    venv_dir, options, enabled=bool(venv_metadata.injected_packages) or main_package.pinned
                )
            )
            package_cooldown: Final[int | None] = _resolve_cooldown(
                main_package.lock_file, options.cooldown, main_package.cooldown_days, modifies_existing=False
            )
            restores = options.existing.force or not venv_dir.is_dir() or not any(venv_dir.iterdir())
            validate_recorded_source(main_package.lock_file, venv_dir)
            main_spec, *injected_specs = [
                _generate_package_spec(package, venv_dir) for package in (packages if restores else (main_package,))
            ]
            replay.enter_context(
                bind_replay_sources(
                    venv_dir,
                    _snapshot_injections(
                        zip(packages[1:], injected_specs, package_pip_args[1:], strict=False),
                        options.cooldown.days,
                        package_cooldown,
                        backend=options.backend.cli or venv_metadata.backend,
                    ),
                    main_package.lock_file,
                    main_record=main_package,
                )
            )
            interpreter, python_from_snapshot = _snapshot_interpreter(venv_dir, venv_metadata, options)
            installed: Final[OperationResult[InstallData]] = install(
                venv_dir,
                [main_package.package] if injected_specs and main_package.package else None,
                [main_spec],
                InstallOptions(
                    local_bin_dir=options.local_bin_dir,
                    local_man_dir=options.local_man_dir,
                    environment=EnvironmentOptions(
                        python=interpreter,
                        python_from_snapshot=python_from_snapshot,
                        venv_args=options.environment.venv_args or venv_metadata.venv_args,
                        python_flag_passed=options.environment.python_flag_passed,
                        fetch_python=options.environment.fetch_python,
                        preinstall_packages=(
                            trusted_recorded_preinstall_packages(main_package.preinstall_packages, venv_dir)
                            if main_package.lock_file is None and restores
                            else None
                        ),
                    ),
                    existing=ExistingOptions(
                        force=options.existing.force, preserve=options.existing.force, replay_injections=False
                    ),
                    pip_args=package_pip_args[0],
                    replay_constraints=main_constraints,
                    verbose=options.verbose,
                    exposure=ExposureOptions(
                        include_dependencies=main_package.exposure.include_dependencies,
                        include_resources_from=main_package.exposure.include_resources_from,
                        suffix=main_package.exposure.suffix,
                    ),
                    record=RecordOptions(
                        expected_apps=main_package.expected_apps,
                        replace_expected_apps=True,
                        lock_file=main_package.lock_file,
                        replace_lock=True,
                        exposure_enabled=venv_metadata.exposure_enabled,
                        pinned=main_package.pinned,
                        cooldown_days=package_cooldown,
                    ),
                    backend=replace(options.backend, cli=options.backend.cli or venv_metadata.backend),
                    cooldown=CooldownOptions(cli_days=package_cooldown if main_package.lock_file is None else None),
                ),
                venv_lock=venv_lock,
            )
            # install left an existing environment alone, so its injected packages must not change it either
            replayed: Final[list[PackageInfo]] = [main_package]
            for inject_package, inject_spec, inject_pip_args in (
                () if installed.data.skipped else zip(packages[1:], injected_specs, package_pip_args[1:], strict=True)
            ):
                with pinned_constraints((*replayed, inject_package)) as replay_constraints:
                    inject_dep(
                        venv_dir,
                        inject_package.package,
                        inject_spec,
                        InjectOptions(
                            pip_args=inject_pip_args,
                            verbose=options.verbose,
                            include_apps=inject_package.exposure.include_apps,
                            include_dependencies=inject_package.exposure.include_dependencies,
                            include_resources_from=inject_package.exposure.include_resources_from,
                            force=options.existing.force,
                            with_suffix=inject_package.exposure.suffix == main_package.exposure.suffix,
                            cooldown_days=_first_cooldown(options.cooldown.days, inject_package.cooldown_days),
                            pinned=inject_package.pinned,
                        ),
                        replay_constraints=replay_constraints,
                        replay=True,
                    )
                replayed.append(inject_package)
            if deferred_messages is not None and not installed.data.skipped:
                verify_replayed_pins(Venv(venv_dir), packages)
    except PipxError as error:
        print(error, file=sys.stderr)  # ruff:ignore[print]  # user-facing CLI output
        return venv_dir.name, False
    if deferred_messages:
        render_messages(tuple(deferred_messages), quiet=0)
    return venv_dir.name, True


def _snapshot_pip_args(
    venv_metadata: PipxMetadata, packages: list[PackageInfo], venv_dir: Path, options: InstallOptions
) -> list[list[str]]:
    backend = options.backend.cli
    pip_args = options.pip_args
    if backend is None or backend == venv_metadata.backend:
        return [
            with_recorded_index(pip_args, package.pip_args, venv_dir, venv_metadata.backend) for package in packages
        ]

    # recorded pip args can hold options only the recording backend accepts, such as pip's --progress-bar
    environment: Final[str] = f"{venv_metadata.main_package.package}{venv_metadata.main_package.exposure.suffix}"
    translations: Final[list[tuple[list[str], list[str]]]] = [
        translate_pip_args(
            trusted_recorded_pip_args(
                kept_recorded_pip_args(pip_args, package.pip_args, venv_metadata.backend, backend),
                venv_metadata.venv_dir,
            ),
            backend,
            environment,
        )
        for package in packages
    ]
    if dropped := list(
        dict.fromkeys(" ".join(map(redact_url_credentials, other)) for _, other in translations if other)
    ):
        kept: Final[list[str]] = list(
            dict.fromkeys(
                " ".join(map(redact_url_credentials, translated)) for translated, _ in translations if translated
            )
        )
        _LOGGER.warning(
            "%s  Ignoring pip args recorded for the %s backend of %s: %s%s",
            HAZARD,
            venv_metadata.backend,
            environment,
            " ".join(dropped),
            f"; translated for {backend}: {' '.join(kept)}" if kept else "",
        )
    return [[*translated, *pip_args] for translated, _ in translations]


def _reject_non_directory_store_entry(venv_dir: Path, package_name: str) -> None:
    if not venv_dir.is_dir() and (venv_dir.exists() or venv_dir.is_symlink()):
        msg = f"Cannot install {package_name}: {venv_dir} is not a directory. Move or remove it and try again."
        raise PipxError(msg)


def _resolve_cooldown(
    lock_file: Path | None,
    requested: CooldownOptions,
    stored: int | None,
    *,
    modifies_existing: bool,
) -> int | None:
    if modifies_existing and lock_file is not None and requested.cli_days is not None:
        msg = "--cooldown cannot modify a locked environment"
        raise PipxError(msg)
    if lock_file is not None:
        return stored
    # PIPX_COOLDOWN states a current machine-wide policy, so it outranks the cooldown the venv was last installed with
    return _first_cooldown(requested.cli_days, requested.env_days, stored)


def _generate_package_spec(package_info: PackageInfo, venv_dir: Path) -> str:
    if not package_info.package_or_url:
        msg = f"A package spec is not available for {package_info.package}"
        raise PipxError(msg)

    validate_recorded_source(package_info.package_or_url, venv_dir)
    if package_info.package == package_info.package_or_url:
        return f"{package_info.package}=={package_info.package_version}"
    return package_info.package_or_url


def _snapshot_injections(
    packages: Iterator[tuple[PackageInfo, str, list[str]]],
    days: int | None,
    main_cooldown: int | None,
    *,
    backend: str,
) -> Iterator[ReplaySource]:
    for package, spec, args in packages:
        cooldown = _first_cooldown(days, package.cooldown_days, main_cooldown)
        if backend == PIP:
            assert_single_pip_cutoff(args, cooldown)
        yield ReplaySource(
            package.package or "",
            spec,
            args,
            cooldown,
            package if package.pinned else None,
            tuple(package.expected_apps),
            preferred_version=package.package_version if not package.pinned else None,
        )


def _snapshot_interpreter(venv_dir: Path, metadata: PipxMetadata, options: InstallOptions) -> tuple[str | None, bool]:
    environment: Final[EnvironmentOptions] = options.environment
    recorded: Final[str | None] = (
        None if environment.python_flag_passed else _get_python_interpreter(metadata.source_interpreter)
    )
    python = recorded or environment.python
    python_from_snapshot = recorded is not None
    if options.existing.force and metadata.main_package.lock_file is None and venv_dir.is_dir():
        previous: Final[PipxMetadata] = PipxMetadata(venv_dir)
        _, venv_python, _ = get_venv_paths(venv_dir)
        if previous.main_package.lock_file is None and venv_python.is_file():
            # An in-place install keeps the target's interpreter, including the existing Python symlinks.
            original: Final[Path | None] = recordable_interpreter(venv_python) or previous.source_interpreter
            python = _get_python_interpreter(original) or environment.python or python
            python_from_snapshot = False
    return python, python_from_snapshot


def _get_python_interpreter(source_interpreter: Path | None) -> str | None:
    if source_interpreter is None:
        return None
    if (reason := _distrusted_interpreter(source_interpreter)) is None:
        return str(source_interpreter)

    print(  # ruff:ignore[print]  # user-facing CLI output
        pipx_wrap(
            f"""
            The exported python interpreter '{source_interpreter}' is ignored
            as {reason}; using the default python instead.
            """,
            stream=sys.stdout,
        )
    )

    return None


def _distrusted_interpreter(python: Path) -> str | None:
    if not python.is_file():
        return "not found"
    # the snapshot can outlive the interpreter it names, and whoever creates that path again picks what runs here
    resolved: Final[Path] = python.resolve()
    if any((path.parent.parent / "pyvenv.cfg").is_file() for path in {python, resolved}):
        return "it is inside a virtual environment, which can be removed and created again"
    if (location := changeable_by_others(python) or changeable_by_others(resolved)) is not None:
        return f"another account can change {location}"
    return None


def install(
    venv_dir: Path | None,
    package_names: list[str] | None,
    package_specs: list[str],
    options: InstallOptions,
    *,
    venv_lock: BaseFileLock | None = None,
) -> OperationResult[InstallData]:
    """Install a package into its own environment and expose its apps.

    :param venv_dir: the directory of the environment, derived from the package when None.
    :param package_names: the names of the packages to install, one per spec.
    :param package_specs: the package specs to install.
    :param options: the options of the installation.
    :param venv_lock: the lock of the environment when the caller holds it already.
    :returns: the result of the installation.
    """
    validate_suffix(options.exposure.suffix)
    messages: Final[list[OutputMessage]] = []
    prepared: Final[_PreparedInstall] = _prepare_install(package_names, package_specs, options, messages=messages)
    if prepared.failure is not None:
        package_spec, prepare_error = prepared.failure
        return _finish_install(
            OperationResult(
                command=("install",),
                data=InstallData(packages=(), skipped=()),
                messages=(OutputMessage(text=str(prepare_error), stream=OutputStream.STDERR, level=OutputLevel.ERROR),),
                exit_code=ExitCode(1),
                errors=(
                    OperationError(
                        code="package_install_failed",
                        message=prepare_error.raw_message,
                        environment=redact_url_credentials(package_spec),
                        backend_output=prepare_error.backend_output,
                    ),
                ),
            ),
            emit_output=options.emit_output,
        )

    venv_container: Final[VenvContainer] = VenvContainer(venv_dir.parent if venv_dir is not None else CTX.venvs)
    run: Final[_InstallRun] = _InstallRun(
        options=options,
        lock_file=prepared.lock_file,
        venv_container=venv_container,
        venv_lock=venv_lock,
        messages=messages,
        packages=[],
        skipped=[],
        failures=[],
    )
    for package_name, package_spec, package_python in zip(
        prepared.package_names, package_specs, prepared.interpreters, strict=False
    ):
        if venv_dir is None:
            venv_dir = venv_container.get_venv_dir(f"{package_name}{options.exposure.suffix}")
        proceed: Final[bool] = _install_into_venv(run, venv_dir, package_name, package_spec, package_python)
        venv_dir = None
        if not proceed:
            break

    return _finish_install(
        OperationResult(
            command=("install",),
            data=InstallData(packages=tuple(run.packages), skipped=tuple(run.skipped)),
            messages=tuple(run.messages),
            exit_code=ExitCode(1 if run.failures else 0),
            errors=tuple(
                OperationError(
                    code="package_install_failed",
                    message=f.error,
                    environment=f.environment,
                    backend_output=f.backend_output,
                )
                for f in run.failures
            ),
            succeeded=bool(run.packages or run.skipped),
        ),
        emit_output=options.emit_output,
    )


def _prepare_install(
    package_names: list[str] | None,
    package_specs: list[str],
    options: InstallOptions,
    *,
    messages: list[OutputMessage],
) -> _PreparedInstall:
    try:
        lock_file: Final[Path | None] = _validate_install_options(package_specs, options)
        python: Final[str] = options.environment.python or get_default_python()
    except PipxError as error:
        return _PreparedInstall(lock_file=None, package_names=[], interpreters=[], failure=(package_specs[0], error))

    names, resolution_failure, interpreters = _resolve_package_names(
        package_names, package_specs, python, options, messages=messages
    )
    return _PreparedInstall(
        lock_file=lock_file, package_names=names, interpreters=interpreters, failure=resolution_failure
    )


def _validate_install_options(package_specs: Sequence[str], options: InstallOptions) -> Path | None:
    for spec in package_specs:
        validate_script_install(spec, options.pip_args)
    if options.existing.upgrade_strategy is not None and not options.existing.upgrade:
        msg = "--upgrade-strategy requires --upgrade"
        raise PipxError(msg)
    if options.record.expected_apps and len(package_specs) != 1:
        msg = "--app accepts one package spec"
        raise PipxError(msg)
    if options.record.lock_file is None:
        return None
    if len(package_specs) != 1:
        msg = "--lock accepts one package spec"
        raise PipxError(msg)
    if options.environment.preinstall_packages:
        msg = "--lock cannot be combined with --preinstall"
        raise PipxError(msg)
    if options.existing.upgrade:
        msg = "--lock cannot be combined with --upgrade; use --force to apply a new lock"
        raise PipxError(msg)
    if options.cooldown.cli_days is not None:
        msg = "--lock cannot be combined with --cooldown"
        raise PipxError(msg)
    lock_file: Final[Path] = options.record.lock_file.expanduser().resolve()
    if not _PYLOCK_NAME.fullmatch(lock_file.name):
        msg = f"Rename the lock file {lock_file.name!r} to pylock.toml or pylock.<name>.toml"
        raise PipxError(msg)
    if not lock_file.is_file():
        msg = f"Lock file does not exist: {lock_file}"
        raise PipxError(msg)
    return lock_file


@dataclass(frozen=True, slots=True, kw_only=True)
class _PreparedInstall:
    lock_file: Path | None
    package_names: list[str]
    interpreters: list[str]
    failure: tuple[str, PipxError] | None


def _resolve_package_names(
    package_names: list[str] | None,
    package_specs: list[str],
    python: str,
    options: InstallOptions,
    *,
    messages: list[OutputMessage],
) -> _ResolvedPackageNames:
    if package_names is not None and len(package_names) == len(package_specs):
        return _ResolvedPackageNames(
            names=package_names, resolution_failure=None, interpreters=[python] * len(package_specs)
        )

    # a lock file already pins every version, leaving PIPX_COOLDOWN nothing to constrain
    cooldown_days: Final[int | None] = None if options.record.lock_file is not None else options.cooldown.days
    expected_apps: Final[tuple[str, ...]] = tuple(options.record.expected_apps)
    resolved: Final[list[str]] = []
    interpreters: Final[list[str]] = []
    for package_spec in package_specs:
        interpreter = python
        try:  # ruff:ignore[too-many-statements-in-try-clause]  # one PipxError handler must cover the whole per-spec name resolution
            if (script_name := script_name_from_spec(package_spec, expected_apps)) is not None:
                resolved.append(script_name)
                interpreters.append(interpreter)
                continue
            try:
                name = package_name_from_spec(
                    package_spec,
                    interpreter,
                    pip_args=options.pip_args,
                    verbose=options.verbose,
                    backend=options.backend,
                    cooldown_days=cooldown_days,
                )
            except IncompatiblePythonError as error:
                # reading the name off a local project already runs an install, so the constraint surfaces here first
                interpreter = _supported_python(
                    error.constraint,
                    options.environment,
                    messages=messages,
                )
                name = package_name_from_spec(
                    package_spec,
                    interpreter,
                    pip_args=options.pip_args,
                    verbose=options.verbose,
                    backend=options.backend,
                    cooldown_days=cooldown_days,
                )
            resolved.append(name)
            interpreters.append(interpreter)
        except PipxError as error:
            return _ResolvedPackageNames(
                names=resolved, resolution_failure=(package_spec, error), interpreters=interpreters
            )
    return _ResolvedPackageNames(names=resolved, resolution_failure=None, interpreters=interpreters)


class _ResolvedPackageNames(NamedTuple):
    names: list[str]
    resolution_failure: tuple[str, PipxError] | None
    interpreters: list[str]


def _supported_python(
    constraint: SpecifierSet,
    environment: EnvironmentOptions,
    *,
    messages: list[OutputMessage],
) -> str:
    if environment.python_flag_passed:
        msg = (
            f"The Python you named does not satisfy {str(constraint)!r}, which this package requires. "
            f"Name one that does, or leave --python out and let pipx choose."
        )
        raise PipxError(msg)
    if environment.python_from_snapshot:
        msg = (
            f"The snapshot could not be restored with a Python that satisfies {str(constraint)!r}. "
            "Pass --python with a compatible interpreter to replace the recorded choice."
        )
        raise PipxError(msg)
    interpreter: Final[str] = interpreter_for(constraint, environment.fetch_python)
    messages.append(
        OutputMessage(text=f"This package needs Python {constraint}, so pipx used {interpreter}.", notice=True)
    )
    return interpreter


def _finish_install(result: OperationResult[InstallData], *, emit_output: bool) -> OperationResult[InstallData]:
    if not emit_output:
        return result
    if result.errors:
        render_messages(
            tuple(message for message in result.messages if message.level is OutputLevel.NORMAL),
            quiet=0,
        )
        raise PipxError(next(message.text for message in result.messages if message.level is OutputLevel.ERROR))
    render_result(result, output=OutputFormat.HUMAN, quiet=0)
    return result


@dataclass(frozen=True, slots=True, kw_only=True)
class InstallData(OperationData):
    """Result data of the install command.

    :ivar packages: the installed packages.
    :ivar skipped: the install requests that were skipped, with the reason.
    """

    packages: tuple[_InstalledPackage, ...]
    skipped: tuple[_SkippedInstall, ...]


@dataclass(frozen=True, slots=True, kw_only=True)
class _InstallRun:
    options: InstallOptions
    lock_file: Path | None
    venv_container: VenvContainer
    venv_lock: BaseFileLock | None
    messages: list[OutputMessage]
    packages: list[_InstalledPackage]
    skipped: list[_SkippedInstall]
    failures: list[_FailedInstall]


def _install_into_venv(
    run: _InstallRun,
    venv_dir: Path,
    package_name: str,
    package_spec: str,
    package_python: str,
) -> bool:
    options: Final[InstallOptions] = run.options
    with run.venv_lock or run.venv_container.venv_lock(venv_dir):
        try:  # ruff:ignore[too-many-statements-in-try-clause]  # one PipxError handler must cover the whole existing-venv resolution
            venv_dir = recover_reinstall(venv_dir, enabled=not options.existing.reinstall)
            _reject_non_directory_store_entry(venv_dir, package_name)
            exists: Final[bool] = venv_dir.exists() and any(venv_dir.iterdir())
            installs_pip: Final[bool] = canonicalize_name(package_name) == "pip"
            venv = Venv(
                venv_dir,
                python=package_python,
                verbose=options.verbose,
                # `pipx install pip` needs pip, which uv venvs lack; an explicit --backend uv still reaches
                # assert_not_pip_under_uv and fails
                backend=BackendOptions(cli=options.backend.cli or PIP) if installs_pip else options.backend,
            )
            recorded_lock: Final[Path | None] = venv.pipx_metadata.main_package.lock_file
            required_lock: Final[Path | None] = (
                run.lock_file if options.record.replace_lock else run.lock_file or recorded_lock
            )
            build: Final[_EnvironmentBuild] = _EnvironmentBuild(
                creation=_VenvCreation(
                    venv_args=options.environment.venv_args,
                    override_shared=installs_pip,
                    exposure_enabled=venv.pipx_metadata.exposure_enabled
                    if options.record.exposure_enabled is None
                    else options.record.exposure_enabled,
                    preinstall_packages=_preinstall_for_install(options, required_lock),
                ),
                pip_args=options.pip_args,
                replay_constraints=options.replay_constraints,
                package_name=package_name,
                package_spec=package_spec,
                force_reinstall=options.existing.force and exists,
                exposure=options.exposure,
                expected_apps=tuple(
                    dict.fromkeys(
                        options.record.expected_apps
                        if options.record.replace_expected_apps
                        else options.record.expected_apps or venv.pipx_metadata.main_package.expected_apps
                    )
                ),
                lock_file=required_lock,
                cooldown_days=_resolve_cooldown(
                    required_lock,
                    options.cooldown,
                    _first_cooldown(options.record.cooldown_days, venv.pipx_metadata.main_package.cooldown_days),
                    modifies_existing=exists and options.existing.force,
                ),
                pinned=(
                    venv.pipx_metadata.main_package.pinned if options.record.pinned is None else options.record.pinned
                ),
            )
            if exists:
                existing: Final[_ExistingInstall] = _handle_existing_install(
                    venv, build, options, python=package_python
                )
                run.messages.extend(existing.messages)
                run.packages.extend(existing.packages)
                run.skipped.extend(existing.skipped)
                if not existing.continue_install:
                    return True
                _reject_dropping_injections(venv, build.lock_file)
                # --force reuses the environment, so --python does not switch it; `pipx reinstall --python` does
                if (
                    options.environment.python_flag_passed
                    and (recorded := venv.pipx_metadata.source_interpreter) is not None
                    and recorded.is_file()
                ):
                    venv.python = str(recorded)
        except PipxError as error:
            _record_install_failure(run.failures, run.messages, venv_dir.name, error)
            return False

        built: Final[Venv | None] = _build_and_expose(run, venv, venv_dir, build, exists=exists)
        if built is None:
            return False
        run.packages.append(_installed_package(built, package_name))
        return True


# holds everything needed to fill a venv, letting pipx repeat it when the first interpreter turns out unsupported
@dataclass(frozen=True, slots=True, kw_only=True)
class _EnvironmentBuild:
    creation: _VenvCreation
    pip_args: list[str]
    replay_constraints: Path | None
    package_name: str
    package_spec: str
    force_reinstall: bool
    exposure: ExposureOptions
    expected_apps: tuple[str, ...]
    lock_file: Path | None
    cooldown_days: int | None
    pinned: bool

    def run(self, venv: Venv, *, preserve_injections: bool = False) -> VenvMetadata:
        if validate_script_install(self.package_spec, self.pip_args):
            mkdir_managed(venv.root, mode=0o700)
        venv.create_venv(self.creation.venv_args, self.pip_args, override_shared=self.creation.override_shared)
        venv.pipx_metadata.exposure_enabled = self.creation.exposure_enabled
        venv.pipx_metadata.environment = venv.root.name
        # pipx writes the record last; a kill before it must not leave what looks like a pre-0.15 environment
        with marked_unfinished(venv.root):
            preinstalls = prepare_replay_sources(
                venv,
                ReplaySource(
                    self.package_name,
                    self.package_spec,
                    self.pip_args,
                    self.cooldown_days,
                    expected_apps=self.expected_apps,
                ),
                self.creation.preinstall_packages,
            )
            if preinstalls:
                with preserve_injection_sources(venv, self.package_name, enabled=preserve_injections) as constraints:
                    preinstall_pip_args: Final[list[str]] = drop_main_editable(self.pip_args).copy()
                    add_replay_constraints(preinstall_pip_args, constraints)
                    for dependency in preinstalls:
                        venv.upgrade_package_no_metadata(
                            dependency,
                            preinstall_pip_args,
                            cooldown_days=self.cooldown_days if self.lock_file is None else None,
                        )
            return venv.install_package(
                package_name=self.package_name,
                package_or_url=self.package_spec,
                pip_args=self.pip_args,
                replay_constraints=self.replay_constraints,
                install_only_pip_args=["--force-reinstall"] if self.force_reinstall else None,
                exposure=self.exposure,
                is_main_package=True,
                injection=preserve_injections,
                expected_apps=self.expected_apps,
                lock_file=self.lock_file,
                cooldown_days=self.cooldown_days,
                pinned=self.pinned,
                preinstall_packages=self.creation.preinstall_packages,
            )


@dataclass(frozen=True, slots=True, kw_only=True)
class _VenvCreation:
    venv_args: list[str]
    override_shared: bool
    exposure_enabled: bool
    preinstall_packages: list[str] | None


def _preinstall_for_install(options: InstallOptions, lock_file: Path | None) -> list[str] | None:
    if lock_file is not None:
        if options.environment.preinstall_packages:
            msg = "--lock cannot be combined with --preinstall"
            raise PipxError(msg)
        return []
    return options.environment.preinstall_packages


def _handle_existing_install(
    venv: Venv, build: _EnvironmentBuild, options: InstallOptions, *, python: str
) -> _ExistingInstall:
    messages: Final[list[OutputMessage]] = []
    if options.existing.upgrade or options.existing.force:
        venv.pipx_metadata.require_source("updating")
    if not options.existing.reinstall and options.existing.force and options.environment.python_flag_passed:
        messages.append(
            OutputMessage(
                text="pipx ignores --python when you pass --force. To switch interpreters, run:",
                wrap_indent="",
            )
        )
        messages.append(OutputMessage(text=f"pipx reinstall {venv.name} --python {python}"))
    if options.existing.force:
        messages.append(OutputMessage(text=f"Installing to existing venv {venv.name!r}"))
        return _ExistingInstall(
            continue_install=True,
            packages=(),
            skipped=(),
            messages=tuple(messages),
        )
    if options.existing.upgrade:
        reason, upgrade_messages = _upgrade_existing_venv(venv, build, options)
        messages.extend(upgrade_messages)
        return _ExistingInstall(
            continue_install=False,
            packages=(_installed_package(venv, build.package_name),) if reason is None else (),
            skipped=(_SkippedInstall(environment=venv.name, package=build.package_name, reason=reason),)
            if reason is not None
            else (),
            messages=tuple(messages),
        )

    installed_version: Final[str] = escape_control_chars(venv.pipx_metadata.main_package.package_version)
    messages.append(
        OutputMessage(
            text=(
                f"{venv.name!r}{f' ({installed_version})' if installed_version else ''} is already installed. Not\n"
                f"modifying existing installation in '{escape_control_chars(str(venv.root))}'.\n"
                "Pass '--force' to force installation, or use\n"
                f"'pipx upgrade {escape_control_chars(venv.name)}' to upgrade."
            ),
            wrap_indent="",
        )
    )
    return _ExistingInstall(
        continue_install=False,
        packages=(),
        skipped=(_SkippedInstall(environment=venv.name, package=build.package_name, reason="already-installed"),),
        messages=tuple(messages),
    )


@dataclass(frozen=True, slots=True, kw_only=True)
class _ExistingInstall:
    continue_install: bool
    packages: tuple[_InstalledPackage, ...]
    skipped: tuple[_SkippedInstall, ...]
    messages: tuple[OutputMessage, ...]


def _upgrade_existing_venv(
    venv: Venv, build: _EnvironmentBuild, options: InstallOptions
) -> tuple[str | None, tuple[OutputMessage, ...]]:
    from pipx.script import local_script  # ruff:ignore[import-outside-top-level]  # distinguishes local scripts from named upgrades

    package_metadata = venv.pipx_metadata.main_package
    installed_version: Final[str] = package_metadata.package_version
    explicit_script: Final[bool] = local_script(build.package_spec) is not None
    if package_metadata.lock_file is not None:
        skip = ("locked", locked_package_message(venv.name))
    elif not explicit_script and package_spec_satisfied(
        build.package_spec,
        build.package_name,
        installed_version,
        package_metadata.package_or_url or build.package_name,
    ):
        skip = (
            "already-satisfied",
            (
                f"{build.package_name} {escape_control_chars(installed_version)} already satisfies "
                f"{escape_control_chars(redact_url_credentials(build.package_spec))}"
            ),
        )
    elif package_metadata.pinned:
        skip = ("pinned", f"Not upgrading pinned package {venv.name}. Run `pipx unpin {venv.name}` to unpin it.")
    else:
        skip = None
    if skip is not None:
        validate_expected_apps(venv, build.package_name, build.expected_apps)
        _record_expected_apps(venv, build.expected_apps)
        reason, message = skip
        return reason, (OutputMessage(text=message),)

    if not explicit_script and would_replace_direct_source(package_metadata.package_or_url, build.package_spec):
        msg = f"Use `pipx upgrade {venv.name}` to keep its recorded source, or add `--force` to change sources."
        raise PipxError(msg)

    with preserve_venv(venv.root, enabled=bool(build.expected_apps)):
        main_pip_args: Final[list[str]] = with_recorded_index(
            options.pip_args, package_metadata.pip_args, venv.root, venv.backend_name
        )
        venv.validate_pip_cutoff(main_pip_args, build.cooldown_days)
        venv.check_upgrade_shared_libs(pip_args=main_pip_args, verbose=options.verbose)
        venv.upgrade_packaging_libraries(main_pip_args)
        previous_resource_paths: Final[set[Path]] = get_expected_venv_resource_paths(
            venv, options.local_bin_dir, options.local_man_dir
        )
        venv.upgrade_package(
            build.package_name,
            build.package_spec,
            main_pip_args,
            exposure=package_metadata.exposure,
            is_main_package=True,
            upgrade_only_pip_args=[f"--upgrade-strategy={options.existing.upgrade_strategy}"]
            if options.existing.upgrade_strategy is not None
            else None,
            expected_apps=build.expected_apps,
            cooldown_days=build.cooldown_days,
        )
        validate_expected_apps(venv, build.package_name, build.expected_apps)
        package_metadata = venv.pipx_metadata.main_package
        if venv.pipx_metadata.exposure_enabled:
            expose_package_resources(package_metadata, options.local_bin_dir, options.local_man_dir, force=False)
            remove_stale_venv_resources(previous_resource_paths, venv, options.local_bin_dir, options.local_man_dir)
    return None, (
        OutputMessage(
            text=unwrapped(
                f"""
                upgraded package {escape_control_chars(venv.name)} from {escape_control_chars(installed_version)} to
                {escape_control_chars(package_metadata.package_version)}
                (location: {escape_control_chars(str(venv.root))})
                """
            ),
            wrap_indent="",
        ),
    )


def _record_expected_apps(venv: Venv, expected_apps: Sequence[str]) -> None:
    expected: Final[list[str]] = list(dict.fromkeys(expected_apps))
    if venv.pipx_metadata.main_package.expected_apps == expected:
        return
    venv.pipx_metadata.main_package = replace(venv.pipx_metadata.main_package, expected_apps=expected)
    venv.pipx_metadata.write()


@dataclass(frozen=True, slots=True, kw_only=True)
class _SkippedInstall:
    environment: str
    package: str
    reason: str


def _reject_dropping_injections(venv: Venv, lock_file: Path | None) -> None:
    # a lock rebuild cannot replay injections, so refuse before backing up the environment rather than drop them
    if lock_file is not None and (injected := sorted(venv.pipx_metadata.injected_packages)):
        msg = (
            f"Cannot install {venv.name} from {lock_file}: it would remove the injected packages "
            f"{', '.join(injected)}. Add them to the lock file if you need them, then run "
            f"`pipx uninject {venv.name} {' '.join(injected)}`."
        )
        raise PipxError(msg, wrap_message=False)


def _record_install_failure(
    failures: list[_FailedInstall],
    messages: list[OutputMessage],
    environment: str,
    error: PipxError,
) -> None:
    failures.append(
        _FailedInstall(environment=environment, error=error.raw_message, backend_output=error.backend_output)
    )
    messages.append(OutputMessage(text=str(error), stream=OutputStream.STDERR, level=OutputLevel.ERROR))


@dataclass(frozen=True, slots=True, kw_only=True)
class _FailedInstall:
    environment: str
    error: str
    backend_output: str


def _build_and_expose(
    run: _InstallRun,
    venv: Venv,
    venv_dir: Path,
    build: _EnvironmentBuild,
    *,
    exists: bool,
) -> Venv | None:
    options: Final[InstallOptions] = run.options
    previous: Final[PackageInfo] = venv.pipx_metadata.main_package
    publication: Final[RebuildPublication | None] = (
        _capture_rebuild_publication(venv, options)
        if exists and options.existing.replay_injections and not options.existing.reinstall
        else None
    )
    previous_resource_paths: Final[set[Path]] = get_expected_venv_resource_paths(
        venv, options.local_bin_dir, options.local_man_dir
    )
    preserve_existing_venv: Final[bool] = exists and (
        options.existing.preserve
        or options.existing.force
        or bool(build.expected_apps or options.exposure.include_resources_from)
        or bool(build.creation.preinstall_packages or venv.pipx_metadata.main_package.preinstall_packages)
        or build.lock_file is not None
    )
    try:  # ruff:ignore[too-many-statements-in-try-clause]  # one handler must roll back the whole build-and-expose sequence on failure
        if build.creation.preinstall_packages:
            build = replace(
                build,
                creation=replace(
                    build.creation,
                    preinstall_packages=[resolve_local_path(spec) for spec in build.creation.preinstall_packages],
                ),
            )
        with (
            preserve_venv(venv_dir, enabled=exists, copy_upfront=preserve_existing_venv) as venv_backup,
            _build_install(venv, build, run, venv_backup, exists=exists) as installed,
        ):
            messages: Final[list[OutputMessage]] = []
            replayed: list[str] = []
            with defer_post_install_actions(enabled=publication is not None) as deferred:
                if publication is not None and _should_replay_injections(venv, installed, previous):
                    with force_replaces_only(publication.resources):
                        messages.extend(
                            _restore_injections(venv, installed, options, original_suffix=previous.exposure.suffix)
                        )
                    installed.pipx_metadata.read()
                    replayed = [
                        name
                        for name, package in installed.pipx_metadata.injected_packages.items()
                        if package.exposure.include_apps
                    ]
                validate_expected_apps(installed, build.package_name, build.expected_apps)
                messages.extend(
                    run_post_install_actions(
                        installed,
                        build.package_name,
                        options.local_bin_dir,
                        options.local_man_dir,
                        venv_dir,
                        force=options.existing.force,
                        previous_resource_paths=(
                            publication.unchanged_paths()
                            if publication is not None and not installed.pipx_metadata.exposure_enabled
                            else previous_resource_paths
                        ),
                    )
                )
                if publication is not None:
                    _commit_install_publication(
                        publication, venv_backup, installed, replayed, force=options.existing.force
                    )

            messages.extend(deferred or ())
        run.messages.extend(messages)
        venv = installed
    except (Exception, KeyboardInterrupt) as error:
        # any failure, an interrupt included, rolls back a new environment; pipx reports only a PipxError
        if not exists:
            venv.remove_venv()
        if not isinstance(error, PipxError):
            raise
        _record_install_failure(run.failures, run.messages, venv.name, error)
        return None
    return venv


def _capture_rebuild_publication(venv: Venv, options: InstallOptions) -> RebuildPublication:
    from pipx.commands.reinstall import RebuildPublication  # ruff:ignore[import-outside-top-level]  # reinstall imports install

    return RebuildPublication.capture(venv, options.local_bin_dir, options.local_man_dir)


def _build_install(
    venv: Venv, build: _EnvironmentBuild, run: _InstallRun, backup: VenvBackup, *, exists: bool
) -> AbstractContextManager[Venv]:
    options: Final[InstallOptions] = run.options
    recorded: Final[PackageInfo] = venv.pipx_metadata.main_package
    if (
        build.lock_file is None
        and build.creation.preinstall_packages is None
        and (recorded.preinstall_packages is None or recorded.preinstall_packages)
    ):
        build = replace(
            build,
            creation=replace(
                build.creation,
                preinstall_packages=trusted_recorded_preinstall_packages(recorded.preinstall_packages, venv.root),
            ),
            pip_args=with_recorded_index(
                build.pip_args,
                extract_index_options(recorded.pip_args, backend=venv.backend_name),
                venv.root,
                venv.backend_name,
            ),
        )
    if build.lock_file is None:
        venv.validate_pip_cutoff(build.pip_args, build.cooldown_days)
    venv.check_upgrade_shared_libs(pip_args=options.pip_args, verbose=options.verbose)
    if run.lock_file is None and not options.record.replace_lock:
        validate_recorded_source(recorded.lock_file, venv.root)
    if exists and (build.lock_file is not None or (options.record.replace_lock and recorded.lock_file is not None)):
        backup.remove_venv()
        venv = Venv(
            venv.root, python=venv.python, verbose=options.verbose, backend=BackendOptions(cli=venv.backend_name)
        )
    return _install_on_supported_python(venv, build, options, venv_backup=backup, messages=run.messages)


@contextmanager
def _install_on_supported_python(
    venv: Venv,
    build: _EnvironmentBuild,
    options: InstallOptions,
    *,
    venv_backup: VenvBackup,
    messages: list[OutputMessage],
) -> Generator[Venv]:
    preserve_injections: Final[bool] = (
        options.existing.replay_injections and build.lock_file is None and bool(venv.pipx_metadata.injected_packages)
    )
    try:
        # uv installs onto an interpreter above the package's upper bound, so ask the metadata as well
        constraint = build.run(venv, preserve_injections=preserve_injections).unsupported_python
    except IncompatiblePythonError as error:
        constraint = error.constraint
    if constraint is None:
        if preserve_injections:
            verify_injection_dependencies(venv)
        yield venv
        return

    interpreter: Final[str] = _supported_python(
        constraint,
        options.environment,
        messages=messages,
    )
    from pipx.commands.reinstall import bind_reinstall_sources  # ruff:ignore[import-outside-top-level]  # reinstall imports install

    with bind_reinstall_sources(venv, venv.root, None, None) if preserve_injections else nullcontext():
        venv_backup.remove_venv()
        # the rebuild deletes the recorded backend; resolving it again could switch installer and index
        rebuilt: Final[Venv] = Venv(
            venv.root, python=interpreter, verbose=options.verbose, backend=BackendOptions(cli=venv.backend_name)
        )
        replace(build, force_reinstall=False).run(rebuilt)
        yield rebuilt


def _should_replay_injections(previous: Venv, installed: Venv, original: PackageInfo) -> bool:
    return (
        installed is not previous
        and original.lock_file is None
        and installed.pipx_metadata.main_package.lock_file is None
        and bool(previous.pipx_metadata.injected_packages)
    )


def _restore_injections(
    venv: Venv, rebuilt: Venv, options: InstallOptions, *, original_suffix: str
) -> list[OutputMessage]:
    from pipx.commands.reinstall import replay_injections  # ruff:ignore[import-outside-top-level]  # reinstall imports install

    backend: Final[BackendOptions] = BackendOptions(cli=rebuilt.backend_name)
    return replay_injections(
        venv,
        canonical_venv_dir=rebuilt.root,
        options=ReinstallOptions(
            local_bin_dir=options.local_bin_dir,
            local_man_dir=options.local_man_dir,
            python=rebuilt.python,
            verbose=options.verbose,
            backend=backend,
        ),
        injected_pip_args=None,
        original_suffix=original_suffix,
    )


def _commit_install_publication(
    publication: RebuildPublication, backup: VenvBackup, venv: Venv, injections: list[str], *, force: bool
) -> None:
    if not venv.pipx_metadata.exposure_enabled:
        publication.commit(backup, venv, [], force_packages=set())
        return
    # Publish the main package last to preserve the scope of --force.
    publication.commit(
        backup,
        venv,
        [*injections, venv.main_package_name],
        force_packages={venv.main_package_name} if force else set(),
        force_owned=frozenset(injections),
    )


def _installed_package(venv: Venv, package_name: str) -> _InstalledPackage:
    package: Final[PackageInfo] = venv.package_metadata[package_name]
    return _InstalledPackage(
        environment=venv.name,
        package=str(package.package),
        version=package.package_version,
        location=str(venv.root),
        interpreter=venv.pipx_metadata.python_version,
        backend=venv.pipx_metadata.backend,
    )


@dataclass(frozen=True, slots=True, kw_only=True)
class _InstalledPackage:
    environment: str
    package: str
    version: str
    location: str
    interpreter: str | None
    backend: str


def _first_cooldown(*candidates: int | None) -> int | None:
    return next((candidate for candidate in candidates if candidate is not None), None)


__all__ = [
    "InstallData",
    "install",
    "install_all",
]
