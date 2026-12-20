from __future__ import annotations

from pipx.constants import (
    COMPLETION_SECTIONS,
    EXIT_CODE_OK,
    EXIT_CODE_REINSTALL_INVALID_PYTHON,
    EXIT_CODE_REINSTALL_VENV_NONEXISTENT,
    MAN_SECTIONS,
    ExitCode,
)
from pipx.emojis import ERROR, HAZARD, SLEEP, STARS

__lazy_modules__ = [
    "contextlib",
    "functools",
    "json",
    "packaging.utils",
    "pathlib",
    "pipx.backends",
    "pipx.commands.common",
    "pipx.commands.inject",
    "pipx.commands.install",
    "pipx.commands.transaction",
    "pipx.fanout",
    "pipx.options",
    "pipx.package_specifier",
    "pipx.paths",
    "pipx.redact",
    "pipx.replay_constraints",
    "pipx.trash",
    "pipx.util",
    "pipx.venv",
    "tempfile",
]

import contextlib
import json
import logging
import os
import stat
from dataclasses import asdict, dataclass, replace
from functools import partial
from pathlib import Path
from tempfile import TemporaryDirectory, mkdtemp
from typing import TYPE_CHECKING, Final

from packaging.utils import canonicalize_name

from pipx.backends import PIP
from pipx.commands.common import (
    add_suffix,
    can_replace_exposed_resource,
    can_symlink,
    defer_post_install_actions,
    drop_links_taken_over,
    expose_package_resources,
    expose_shared_resources_in_order,
    force_replaces_only,
    get_venv_package_infos,
    get_venv_resource_paths,
    resolve_skipped_environments,
)
from pipx.commands.inject import inject_dep
from pipx.commands.install import install
from pipx.commands.transaction import (
    REINSTALL_BACKUP_SUFFIX,
    REINSTALL_RECOVERY_SUFFIX,
    discard_backup,
    import_from_copy,
    missing_reinstall_venvs,
    move_dir,
    recover_reinstall,
    reinstall_metadata,
    reinstall_publication_path,
    restore_backup,
    runs_from_venv,
    trash_directory,
)
from pipx.fanout import fan_out, locked_in_order, uninterrupted
from pipx.options import (
    CooldownOptions,
    EnvironmentOptions,
    ExistingOptions,
    ExposureOptions,
    InjectOptions,
    InstallOptions,
    RecordOptions,
)
from pipx.package_specifier import (
    absolute_pip_index_paths,
    drop_main_editable,
    kept_recorded_pip_args,
    preserve_editable_install,
    translate_pip_args,
    trusted_recorded_pip_args,
    trusted_recorded_preinstall_packages,
    validate_recorded_source,
    with_recorded_index,
)
from pipx.paths import CTX
from pipx.redact import redact_url_credentials
from pipx.replay_constraints import ReplaySource, bind_replay_sources, pinned_constraints, verify_replayed_pins
from pipx.result import OperationData, OperationError, OperationResult, OutputLevel, OutputMessage, OutputStream
from pipx.trash import safe_unlink
from pipx.util import PipxError
from pipx.venv import Venv, VenvContainer

if TYPE_CHECKING:
    from contextlib import AbstractContextManager
    from os import stat_result

    from filelock import BaseFileLock

    from pipx.commands.inject import InjectionData
    from pipx.commands.install import InstallData
    from pipx.commands.transaction import VenvBackup
    from pipx.options import ReinstallOptions
    from pipx.pipx_metadata_file import PackageInfo
    from pipx.result import JsonValue

_LOGGER: Final[logging.Logger] = logging.getLogger(__name__)


def reinstall_all(venv_container: VenvContainer, options: ReinstallOptions) -> OperationResult[ReinstallData]:
    """Reinstall every environment that is not skipped, with its packages and their exposed resources.

    :param venv_container: the container of the environments.
    :param options: the options of the reinstall.
    :returns: the result listing the reinstalled environments.
    """
    candidates: Final[list[Path]] = [*venv_container.iter_venv_dirs(), *sorted(missing_reinstall_venvs())]
    skipped: Final[frozenset[str]] = resolve_skipped_environments(
        (venv_dir.name for venv_dir in candidates), options.skip
    )
    venv_dirs: Final[list[Path]] = [venv_dir for venv_dir in candidates if venv_dir.name not in skipped]
    with expose_shared_resources_in_order(
        (reinstall_metadata(venv_dir) for venv_dir in venv_dirs),
        options.local_bin_dir,
        options.local_man_dir,
    ):
        outcomes: Final[list[OperationResult[ReinstallData]]] = fan_out(
            [partial(_reinstall_locked, venv_container, venv_dir, options) for venv_dir in venv_dirs],
            sequential=options.verbose,
        )
    errors: Final[list[OperationError]] = []
    messages: Final[list[OutputMessage]] = []
    reinstalled: Final[list[_ReinstalledEnvironment]] = []
    for outcome in outcomes:
        errors.extend(outcome.errors)
        messages.extend(outcome.messages)
        if not outcome.errors:
            reinstalled.extend(outcome.data.environments)
    if not reinstalled:
        messages.append(OutputMessage(text=f"No packages reinstalled after running 'pipx reinstall-all' {SLEEP}"))
    return OperationResult(
        command=("reinstall-all",),
        data=ReinstallData(environments=tuple(reinstalled)),
        messages=tuple(messages),
        exit_code=ExitCode(1) if errors else EXIT_CODE_OK,
        errors=tuple(errors),
        succeeded=bool(reinstalled),
    )


def _reinstall_locked(
    venv_container: VenvContainer, venv_dir: Path, options: ReinstallOptions
) -> OperationResult[ReinstallData]:
    try:
        with locked_in_order(venv_container.venv_lock(venv_dir)) as venv_lock:
            return reinstall(venv_dir, options, venv_lock=venv_lock)
    except PipxError as error_raised:
        return OperationResult(
            command=("reinstall",),
            data=ReinstallData(environments=()),
            messages=(OutputMessage(text=str(error_raised), stream=OutputStream.STDERR, level=OutputLevel.ERROR),),
            exit_code=ExitCode(1),
            errors=(
                OperationError(
                    code="environment_reinstall_failed",
                    message=error_raised.raw_message,
                    environment=venv_dir.name,
                    backend_output=error_raised.backend_output,
                ),
            ),
        )


def reinstall(
    venv_dir: Path, options: ReinstallOptions, *, venv_lock: BaseFileLock | None
) -> OperationResult[ReinstallData]:
    """Rebuild an environment from the package spec it was installed from, keeping its exposed apps.

    :param venv_dir: the directory of the environment to rebuild.
    :param options: the options of the reinstall.
    :param venv_lock: the lock the caller holds on the environment, or None.
    :returns: the outcome of the rebuild, or the reason nothing was rebuilt.
    :raises PipxError: when the environment is pinned, has no record of the package it was installed from, or has a
        legacy name whose canonical form names another environment.
    """
    venv_dir = recover_reinstall(venv_dir)
    if not venv_dir.is_dir():
        return _outcome(
            venv_dir.name,
            OutputMessage(text=f"Nothing to reinstall for {venv_dir.name} {SLEEP}"),
            exit_code=EXIT_CODE_REINSTALL_VENV_NONEXISTENT,
        )
    _refuse_canonical_name_taken(venv_dir)

    try:
        Path(options.python).relative_to(venv_dir)
    except ValueError:
        pass
    else:
        return _outcome(
            venv_dir.name,
            OutputMessage(
                text=f"{ERROR} Error, the python executable would be deleted! Change it using the --python option "
                f"or PIPX_DEFAULT_PYTHON environment variable.",
                stream=OutputStream.STDERR,
                level=OutputLevel.ERROR,
            ),
            exit_code=EXIT_CODE_REINSTALL_INVALID_PYTHON,
        )

    venv: Final[Venv] = Venv(venv_dir, verbose=options.verbose, backend=replace(options.backend, cli=None))
    return _rebuild_venv(venv, options, venv.pipx_metadata.require_source("reinstalling"), venv_lock=venv_lock)


def _outcome(environment: str, message: OutputMessage, *, exit_code: ExitCode) -> OperationResult[ReinstallData]:
    return OperationResult(
        command=("reinstall",),
        data=ReinstallData(environments=()),
        messages=(message,),
        exit_code=exit_code,
        errors=(OperationError(code="environment_reinstall_failed", message=message.text, environment=environment),),
    )


def _refuse_canonical_name_taken(venv_dir: Path) -> None:
    canonical_venv_dir: Final[Path] = venv_dir.with_name(canonicalize_name(venv_dir.name))
    if canonical_venv_dir.name == venv_dir.name:
        return
    try:
        destination: Final[os.stat_result] = canonical_venv_dir.lstat()
    except FileNotFoundError:
        return
    # Case-only variants can name the same directory; separate links can share an inode.
    if stat.S_ISDIR(destination.st_mode) and os.path.samestat(destination, venv_dir.lstat()):
        return
    msg: Final[str] = (
        f"{ERROR} Not reinstalling {venv_dir.name}: another environment already uses {canonical_venv_dir.name}."
    )
    raise PipxError(msg)


def _rebuild_venv(
    venv: Venv,
    options: ReinstallOptions,
    package_or_url: str,
    *,
    venv_lock: BaseFileLock | None,
) -> OperationResult[ReinstallData]:
    venv_dir: Final[Path] = venv.root
    main_package: Final[PackageInfo] = venv.pipx_metadata.main_package
    if main_package.pinned:
        msg: Final[str] = (
            f"{ERROR} Package {venv_dir.name} is pinned. Run `pipx unpin {venv_dir.name}` to unpin it first."
        )
        raise PipxError(msg)

    preinstalls = _reinstall_preinstalls(venv, assume_no_preinstalls=options.assume_no_preinstalls)
    main_pip_args, injected_pip_args = _reinstall_args(venv, options, main_package)
    old_resource_paths: Final[set[Path]] = _reinstall_resources(venv, options.local_bin_dir, options.local_man_dir)
    running: Final[bool] = runs_from_venv(venv_dir)
    old_resources: Final[dict[Path, _ResourceIdentity]] = {
        path: identity for path in old_resource_paths if (identity := _resource_identity(path)) is not None
    }
    messages: Final[list[OutputMessage]] = [OutputMessage(text=f"uninstalled {venv.name}! {STARS}")]

    # a legacy environment directory can carry a name that is not canonical; the rebuild uses the canonical one
    canonical_venv_dir: Final[Path] = venv_dir.with_name(canonicalize_name(venv_dir.name))

    reinstall_backup_dir: Path | None = None
    rebuild_dir = venv_dir
    try:  # ruff:ignore[too-many-statements-in-try-clause]  # the whole rebuild must share one handler so any failure restores the backup
        # Defer signals until rollback has the path of the completed backup.
        with uninterrupted():
            reinstall_backup_dir = _create_reinstall_backup(venv_dir)
            if running:
                import_from_copy(reinstall_backup_dir)
        with (
            bind_reinstall_sources(venv, canonical_venv_dir, injected_pip_args, options),
            force_replaces_only(old_resource_paths),
            defer_post_install_actions(enabled=True) as deferred_messages,
        ):
            rebuild_dir = canonical_venv_dir
            installed: Final[OperationResult[InstallData]] = install(
                canonical_venv_dir,
                [venv.main_package_name],
                [package_or_url],
                InstallOptions(
                    local_bin_dir=options.local_bin_dir,
                    local_man_dir=options.local_man_dir,
                    environment=EnvironmentOptions(
                        python=options.python,
                        venv_args=venv.pipx_metadata.venv_args,
                        python_flag_passed=options.python_flag_passed,
                        fetch_python=options.fetch_python,
                        preinstall_packages=preinstalls,
                    ),
                    existing=ExistingOptions(force=True, reinstall=True),
                    pip_args=main_pip_args,
                    verbose=options.verbose,
                    exposure=ExposureOptions(
                        include_dependencies=venv.pipx_metadata.main_package.exposure.include_dependencies,
                        include_resources_from=venv.pipx_metadata.main_package.exposure.include_resources_from,
                        suffix=venv.pipx_metadata.main_package.exposure.suffix,
                    ),
                    record=RecordOptions(
                        expected_apps=venv.pipx_metadata.main_package.expected_apps,
                        lock_file=venv.pipx_metadata.main_package.lock_file,
                        exposure_enabled=venv.pipx_metadata.exposure_enabled,
                        cooldown_days=main_package.cooldown_days,
                    ),
                    cooldown=options.overrides.cooldown if main_package.lock_file is None else CooldownOptions(),
                    backend=(
                        recorded_backend := replace(
                            options.backend, cli=options.backend.cli or venv.pipx_metadata.backend
                        )
                    ),
                    emit_output=False,
                ),
                venv_lock=venv_lock,
            )
            # install does not raise when it does not render, so restore the backup on a failed result too
            _raise_first_error(installed.errors)
            messages.extend(installed.messages)

            messages.extend(
                replay_injections(
                    venv,
                    canonical_venv_dir=canonical_venv_dir,
                    options=replace(options, backend=recorded_backend),
                    injected_pip_args=injected_pip_args,
                    original_suffix=main_package.exposure.suffix,
                )
            )

            rebuilt: Final[Venv] = Venv(canonical_venv_dir, verbose=options.verbose)
            _write_reinstall_publication(
                reinstall_backup_dir, rebuilt, old_resources, options.local_bin_dir, options.local_man_dir
            )
        messages.extend(deferred_messages or ())
        _discard_stale_resources(rebuilt, venv_dir, old_resource_paths, options.local_bin_dir, options.local_man_dir)
    except (Exception, KeyboardInterrupt) as error:
        if reinstall_backup_dir is None or reinstall_publication_path(reinstall_backup_dir).is_file():
            raise
        with uninterrupted():
            restore_backup(reinstall_backup_dir, rebuild_dir, venv_dir)
        if isinstance(error, KeyboardInterrupt):
            _LOGGER.error("%s Interrupted; restored %s.", ERROR, venv.name)  # ruff:ignore[error-instead-of-exception]  # interrupts exit without a traceback
        elif isinstance(error, PipxError):
            _LOGGER.error("%s Reinstall failed; restored %s.", ERROR, venv.name)  # ruff:ignore[error-instead-of-exception]  # expected failures log tracebacks at debug level
            _LOGGER.debug("Reinstall failure", exc_info=True)
        else:
            _LOGGER.exception("%s Reinstall failed; restored %s.", ERROR, venv.name)
        raise
    else:
        # the running pipx keeps importing from the backup, so the trash cleanup of the next pipx run removes it
        discard_backup(reinstall_backup_dir, in_use=running)

    return OperationResult(
        command=("reinstall",),
        data=ReinstallData(environments=(_ReinstalledEnvironment(environment=venv.name),)),
        messages=tuple(messages),
    )


def _reinstall_preinstalls(venv: Venv, *, assume_no_preinstalls: bool) -> list[str] | None:
    package = venv.pipx_metadata.main_package
    if package.lock_file is not None:
        return package.preinstall_packages
    if package.preinstall_packages is None:
        if assume_no_preinstalls:
            return []
        msg = (
            f"{venv.name}: this record has no preinstall history. If you used no --preinstall options, run "
            f"pipx reinstall --assume-no-preinstalls {venv.name}. Otherwise, set main_package.preinstall_packages "
            "to the original requirements in a pipx list --json snapshot and run pipx install-all --force SNAPSHOT."
        )
        raise PipxError(msg)
    return trusted_recorded_preinstall_packages(package.preinstall_packages, venv.root)


def _reinstall_args(
    venv: Venv, options: ReinstallOptions, main_package: PackageInfo
) -> tuple[list[str], dict[str, list[str]]]:
    given: Final[list[str]] = list(options.overrides.pip_args) if main_package.lock_file is None else []
    # checked before the backup, so a refused source leaves the environment as it was
    backend: Final[str] = options.backend.cli or venv.pipx_metadata.backend
    main_pip_args: Final[list[str]] = _repair_pip_args(venv, main_package, given, backend)
    injected_pip_args: Final[dict[str, list[str]]] = {
        name: _repair_pip_args(
            venv, package, given if options.overrides.include_injected and not package.pinned else [], backend
        )
        for name, package in venv.pipx_metadata.injected_packages.items()
    }
    if backend == PIP:
        if main_package.lock_file is None:
            cooldown_days: Final[int | None] = options.overrides.cooldown.days
            venv.validate_pip_cutoff(
                main_pip_args, main_package.cooldown_days if cooldown_days is None else cooldown_days
            )
        venv.check_upgrade_shared_libs(pip_args=main_pip_args, verbose=options.verbose)
    return main_pip_args, injected_pip_args


def _repair_pip_args(venv: Venv, package: PackageInfo, given: list[str], backend: str | None = None) -> list[str]:
    validate_recorded_source(package.package_or_url, venv.root)
    validate_recorded_source(package.lock_file, venv.root)
    recorded_backend: Final[str] = venv.backend_name
    pip_args: Final[list[str]] = (
        with_recorded_index(given, package.pip_args, venv.root, recorded_backend)
        if backend is None or backend == recorded_backend
        else _convert_reinstall_pip_args(venv, package, given, backend)
    )
    return preserve_editable_install(pip_args, package.pip_args, package.package, package_spec=package.package_or_url)


def _convert_reinstall_pip_args(venv: Venv, package: PackageInfo, given: list[str], backend: str) -> list[str]:
    recorded: Final[list[str]] = drop_main_editable(
        trusted_recorded_pip_args(
            kept_recorded_pip_args(given, package.pip_args, venv.backend_name, backend), venv.root
        )
    )
    translated, dropped = translate_pip_args(
        absolute_pip_index_paths(recorded, venv.root) if venv.backend_name == PIP else recorded,
        backend,
        venv.name,
    )
    if dropped:
        _LOGGER.warning(
            "%s  Ignoring pip args recorded for the %s backend of %s: %s",
            HAZARD,
            venv.backend_name,
            package.package,
            " ".join(map(redact_url_credentials, dropped)),
        )
    return [*translated, *given]


def _reinstall_resources(venv: Venv, local_bin_dir: Path, local_man_dir: Path) -> set[Path]:
    package_infos: Final[tuple[PackageInfo, ...] | None] = get_venv_package_infos(venv)
    return get_venv_resource_paths("app", venv.bin_path, local_bin_dir, package_infos).union(
        *(
            get_venv_resource_paths("man", venv.man_path / section, local_man_dir / section, package_infos)
            for section in MAN_SECTIONS
        ),
        *(
            get_venv_resource_paths(
                "completion", venv.man_path.parent / section, CTX.completion_dir / section, package_infos
            )
            for section in COMPLETION_SECTIONS
        ),
    )


def _resource_identity(path: Path) -> _ResourceIdentity | None:
    try:
        details: Final[stat_result] = path.lstat()
    except (OSError, ValueError):
        return None
    return _ResourceIdentity(
        device=details.st_dev,
        inode=details.st_ino,
        mode=details.st_mode,
        size=details.st_size,
        modified=details.st_mtime_ns,
        changed=details.st_ctime_ns,
    )


@dataclass(frozen=True, slots=True, kw_only=True)
class _ResourceIdentity:
    device: int
    inode: int
    mode: int
    size: int
    modified: int
    changed: int


def _create_reinstall_backup(venv_dir: Path) -> Path:
    # keep the backup in the trash rather than beside the venv, so it is not enumerated as a broken environment; when
    # venvs is on another filesystem, moving the venv there and back copies it
    reserved: Final[Path] = Path(
        mkdtemp(prefix=f"{venv_dir.name}-", suffix=REINSTALL_BACKUP_SUFFIX, dir=trash_directory())
    )
    reserved.rmdir()
    backup_dir: Final[Path] = reserved.with_name(
        f"{reserved.name.removesuffix(REINSTALL_BACKUP_SUFFIX)}{REINSTALL_RECOVERY_SUFFIX}"
    )
    move_dir(venv_dir, backup_dir)
    return backup_dir


def bind_reinstall_sources(
    venv: Venv, target: Path, args: dict[str, list[str]] | None, options: ReinstallOptions | None
) -> AbstractContextManager[None]:
    """Bind recorded injections before any package resolver runs in the replacement environment.

    :param venv: the environment holding the source records.
    :param target: the directory where pipx rebuilds it.
    :param args: translated per-injection installer arguments.
    :param options: the requested reinstall options, or None after an interpreter switch.
    :returns: the source-binding scope covering the rebuild.
    """
    records = venv.pipx_metadata.injected_packages
    return bind_replay_sources(
        target,
        (
            ReplaySource(
                name,
                _require_injected_url(package, venv.name),
                _repair_pip_args(venv, package, []) if args is None else args[name],
                options.overrides.cooldown.days
                if options is not None
                and options.overrides.include_injected
                and not package.pinned
                and options.overrides.cooldown.days is not None
                else package.cooldown_days,
                package if package.pinned else None,
                tuple(package.expected_apps),
                preferred_version=package.package_version
                if not package.pinned and (options is None or options.overrides.prefer_recorded_injections)
                else None,
            )
            for name, package in records.items()
        ),
        venv.pipx_metadata.main_package.lock_file,
    )


def _require_injected_url(injected_package: PackageInfo, venv_name: str) -> str:
    # the record types package_or_url as optional, though reinstall metadata always carries it
    if injected_package.package_or_url is None:
        msg: Final[str] = (
            f"Internal Error injecting package {redact_url_credentials(str(injected_package))} into {venv_name}"
        )
        raise PipxError(msg)
    return injected_package.package_or_url


def _raise_first_error(errors: tuple[OperationError, ...]) -> None:
    # raising from a helper keeps the raise out of the caller's try block
    if errors:
        raise errors[0].to_error()


def replay_injections(
    venv: Venv,
    *,
    canonical_venv_dir: Path,
    options: ReinstallOptions,
    injected_pip_args: dict[str, list[str]] | None,
    original_suffix: str,
) -> list[OutputMessage]:
    """Restore the recorded injections into a rebuilt environment.

    :param venv: the environment with the original injected package records.
    :param canonical_venv_dir: the rebuilt environment.
    :param options: the requested installer and exposure settings.
    :param injected_pip_args: verified options by package, or None to reuse the recorded options after a Python change.
    :param original_suffix: the suffix of the original main package.
    :returns: the injection messages.
    """
    messages: Final[list[OutputMessage]] = []
    requested_cooldown: Final[int | None] = options.overrides.cooldown.days
    replayed: Final[list[PackageInfo]] = []
    recorded: Final[dict[str, PackageInfo]] = venv.pipx_metadata.injected_packages
    for injected_name, injected_package in recorded.items():
        cooldown: Final[int | None] = (
            requested_cooldown
            if options.overrides.include_injected and not injected_package.pinned and requested_cooldown is not None
            else injected_package.cooldown_days
        )
        with pinned_constraints((*replayed, injected_package)) as replay_constraints:
            injected: Final[OperationResult[InjectionData]] = inject_dep(
                canonical_venv_dir,
                injected_name,
                _require_injected_url(injected_package, venv.name),
                InjectOptions(
                    pip_args=(
                        _repair_pip_args(venv, injected_package, [])
                        if injected_pip_args is None
                        else injected_pip_args[injected_name]
                    ),
                    verbose=options.verbose,
                    include_apps=injected_package.exposure.include_apps,
                    include_dependencies=injected_package.exposure.include_dependencies,
                    include_resources_from=injected_package.exposure.include_resources_from,
                    force=True,
                    with_suffix=bool(original_suffix) and injected_package.exposure.suffix == original_suffix,
                    backend=options.backend,
                    cooldown_days=cooldown,
                    pinned=injected_package.pinned,
                    emit_output=False,
                ),
                inherit_cooldown=False,
                replay=True,
                replay_constraints=replay_constraints,
            )
        messages.extend(injected.messages)
        replayed.append(injected_package)
    if recorded:
        rebuilt: Final[Venv] = Venv(canonical_venv_dir, verbose=options.verbose)
        _verify_rebuilt_main_version(rebuilt)
        verify_replayed_pins(rebuilt, recorded.values(), validate_python=injected_pip_args is None)
    return messages


def _verify_rebuilt_main_version(venv: Venv) -> None:
    expected: Final[str | None] = venv.pipx_metadata.main_package.package_version
    actual: Final[str | None] = venv.get_venv_metadata_for_package(venv.main_package_name, set()).package_version
    if actual != expected:
        msg = f"Reinjecting packages changed {venv.main_package_name} from {expected} to {actual}."
        raise PipxError(msg)


def _write_reinstall_publication(  # ruff:ignore[too-many-arguments]  # the journal stores the directories and publication policy
    backup: Path,
    rebuilt: Venv,
    resources: dict[Path, _ResourceIdentity],
    local_bin_dir: Path,
    local_man_dir: Path,
    *,
    packages: list[str] | None = None,
    force_packages: frozenset[str] = frozenset(),
    force_owned: frozenset[str] = frozenset(),
) -> None:
    expected: Final[set[Path]] = _get_expected_reinstall_resource_paths(rebuilt, local_bin_dir, local_man_dir, packages)
    dangling: Final[dict[str, dict[str, int]]] = {
        str(path): asdict(identity)
        for path in expected - resources.keys()
        if path.is_symlink() and not path.exists() and (identity := _resource_identity(path)) is not None
    }
    replacements: Final[dict[str, dict[str, dict[str, int] | None]]] = {}
    for name in force_packages | force_owned:
        candidates: Final[set[Path]] = _get_expected_reinstall_resource_paths(
            rebuilt, local_bin_dir, local_man_dir, [name]
        )
        if name in force_owned:
            candidates.intersection_update(resources)
        replacements[name] = {
            str(path): asdict(identity) if (identity := _resource_identity(path)) is not None else None
            for path in candidates
            if can_replace_exposed_resource(path)
        }
    with TemporaryDirectory(dir=backup) as directory:
        staged: Final[Path] = Path(directory) / "publication.json"
        staged.write_text(
            json.dumps({
                "directories": [str(local_bin_dir), str(local_man_dir), str(CTX.completion_dir)],
                "resources": {str(path): asdict(identity) for path, identity in resources.items()},
                "dangling": dangling,
                "replacements": replacements,
                "packages": packages,
            }),
            encoding="utf-8",
        )
        staged.replace(reinstall_publication_path(backup))


def _get_expected_reinstall_resource_paths(
    venv: Venv, local_bin_dir: Path, local_man_dir: Path, packages: list[str] | None = None
) -> set[Path]:
    if not venv.pipx_metadata.exposure_enabled:
        return set()
    resource_paths: Final[set[Path]] = set()
    records: Final[dict[str, PackageInfo]] = venv.package_metadata
    copies: Final[bool] = local_bin_dir.is_dir() and not can_symlink(local_bin_dir)
    for name in records if packages is None else packages:
        package_info: Final[PackageInfo] = records[name]
        resource_paths.update(
            local_bin_dir
            / add_suffix(app_path.resolve().name if copies else app_path.name, package_info.exposure.suffix)
            for app_path in package_info.app_paths_to_expose
        )
        resource_paths.update(
            local_man_dir / man_path.parent.name / man_path.name for man_path in package_info.man_paths_to_expose
        )
        resource_paths.update(
            CTX.completion_dir / completion_path.parent.parent.name / completion_path.parent.name / completion_path.name
            for completion_path in package_info.completion_paths_to_expose
        )
    return resource_paths


def _discard_stale_resources(
    rebuilt: Venv, original: Path, old_resource_paths: set[Path], local_bin_dir: Path, local_man_dir: Path
) -> None:
    lost: Final[set[Path]] = old_resource_paths - _get_expected_reinstall_resource_paths(
        rebuilt, local_bin_dir, local_man_dir
    )
    stale: Final[set[Path]] = drop_links_taken_over(lost, original, rebuilt.root)
    for path in sorted(stale):
        with contextlib.suppress(FileNotFoundError):
            safe_unlink(path)


@dataclass(frozen=True, slots=True, kw_only=True)
class _ReinstalledEnvironment:
    environment: str


@dataclass(frozen=True, slots=True, kw_only=True)
class ReinstallData(OperationData):
    """Result data of the reinstall commands.

    :ivar environments: the environments that were reinstalled.
    """

    environments: tuple[_ReinstalledEnvironment, ...]


@dataclass(frozen=True, slots=True, kw_only=True)
class RebuildPublication:
    """The exposed files in place before an in-place rebuild.

    :param local_bin_dir: the directory for exposed apps.
    :param local_man_dir: the directory for exposed manual pages.
    :param resources: the identities of the environment's exposed files.
    """

    local_bin_dir: Path
    local_man_dir: Path
    resources: dict[Path, _ResourceIdentity]

    @classmethod
    def capture(cls, venv: Venv, local_bin_dir: Path, local_man_dir: Path) -> RebuildPublication:
        """Capture the files owned by the existing environment before they can change.

        :param venv: the environment before the rebuild.
        :param local_bin_dir: the directory for exposed apps.
        :param local_man_dir: the directory for exposed manual pages.
        :returns: the publication state before the rebuild.
        """
        paths: Final[set[Path]] = _reinstall_resources(venv, local_bin_dir, local_man_dir)
        return cls(
            local_bin_dir=local_bin_dir,
            local_man_dir=local_man_dir,
            resources={path: identity for path in paths if (identity := _resource_identity(path)) is not None},
        )

    def unchanged_paths(self) -> set[Path]:
        """Return captured files whose identities still match.

        :returns: the original resource paths still in place.
        """
        return {path for path, identity in self.resources.items() if _resource_identity(path) == identity}

    def commit(
        self,
        backup: VenvBackup,
        venv: Venv,
        packages: list[str],
        *,
        force_packages: set[str],
        force_owned: frozenset[str] = frozenset(),
    ) -> None:
        """Keep the rebuilt environment available if resource publication is interrupted.

        :param backup: the backup whose publication record is written.
        :param venv: the completed environment.
        :param packages: the names of the packages to publish.
        :param force_packages: packages allowed to replace occupied names present at commit time.
        :param force_owned: packages allowed to replace resources owned by the old environment.
        """
        if packages or self.resources:
            backup.commit_publication(
                partial(
                    _write_reinstall_publication,
                    rebuilt=venv,
                    resources=self.resources,
                    local_bin_dir=self.local_bin_dir,
                    local_man_dir=self.local_man_dir,
                    packages=packages,
                    force_packages=frozenset(force_packages),
                    force_owned=force_owned,
                )
            )


def resume_reinstall_publication(backup: Path, original: Path, rebuilt: Path) -> None:
    """Finish publishing a rebuilt environment under its lock.

    :param backup: the previous environment and its publication record.
    :param original: the previous environment's live path.
    :param rebuilt: the committed environment's live path.
    :raises PipxError: when the publication cannot be safely resumed.
    """
    try:
        saved: Final[JsonValue] = json.loads(reinstall_publication_path(backup).read_text(encoding="utf-8"))
    except (OSError, ValueError) as error:
        msg = f"Could not read the resource publication record for {rebuilt.name}."
        raise PipxError(msg) from error
    venv: Final[Venv] = Venv(rebuilt)
    if (
        not isinstance(saved, dict)
        or not isinstance(resources := saved.get("resources"), dict)
        or not isinstance(dangling := saved.get("dangling", {}), dict)
        or not venv.python_path.is_file()
        or venv.pipx_metadata.main_package.package is None
    ):
        msg = f"Could not finish publishing {rebuilt.name}. Its previous environment is backed up at {backup}."
        raise PipxError(msg)
    if saved.get("directories") != [str(CTX.bin_dir), str(CTX.man_dir), str(CTX.completion_dir)]:
        msg = (
            f"Cannot finish publishing {rebuilt.name} after its exposure directories changed. "
            "Restore the previous directory settings and retry."
        )
        raise PipxError(msg)
    already_published: Final[set[Path]] = _reinstall_resources(venv, CTX.bin_dir, CTX.man_dir)
    existing: Final[set[Path]] = _unchanged_resource_paths(resources, already_published)
    names: Final[JsonValue] = saved.get("packages")
    records: Final[dict[str, PackageInfo]] = venv.package_metadata
    replacements: Final[JsonValue] = saved.get("replacements", {})
    if not isinstance(replacements, dict) or (
        names is not None
        and (not isinstance(names, list) or any(not isinstance(name, str) or name not in records for name in names))
    ):
        msg = f"Could not finish publishing {rebuilt.name}. Its previous environment is backed up at {backup}."
        raise PipxError(msg)
    if venv.pipx_metadata.exposure_enabled:
        dangling_paths: Final[set[Path]] = _unchanged_resource_paths(dangling, set())
        for name in records if names is None else map(str, names):
            allowed: Final[set[Path]] = (
                existing if names is None else _publication_replacements(venv.root, replacements.get(name))
            )
            with force_replaces_only(allowed, replace_dangling=dangling_paths):
                expose_package_resources(records[name], CTX.bin_dir, CTX.man_dir, force=names is None or bool(allowed))
    _discard_stale_resources(venv, original, existing, CTX.bin_dir, CTX.man_dir)


def _unchanged_resource_paths(resources: dict[str, JsonValue], already_published: set[Path]) -> set[Path]:
    existing: Final[set[Path]] = set()
    for raw_path, identity in resources.items():
        path: Final[Path] = Path(raw_path)
        if _can_resume_resource(path) and (
            path in already_published
            or (
                isinstance(identity, dict)
                and (current := _resource_identity(path)) is not None
                and asdict(current) == identity
            )
        ):
            existing.add(path)
    return existing


def _can_resume_resource(path: Path) -> bool:
    try:
        directory: Final[Path] = path.parent.resolve()
    except (OSError, RuntimeError, ValueError):
        return False
    return (
        path.is_absolute()
        and ".." not in path.parts
        and (
            directory == CTX.bin_dir
            or directory.is_relative_to(CTX.man_dir)
            or directory.is_relative_to(CTX.completion_dir)
        )
    )


def _publication_replacements(root: Path, planned: JsonValue) -> set[Path]:
    if not isinstance(planned, dict):
        return set()
    # A new path might now belong to another package that this journal published first.
    published: Final[set[Path]] = drop_links_taken_over(
        {path for raw_path in planned if _can_resume_resource(path := Path(raw_path))}, root
    )
    return _unchanged_resource_paths(planned, published)


__all__ = [
    "RebuildPublication",
    "ReinstallData",
    "bind_reinstall_sources",
    "reinstall",
    "reinstall_all",
    "replay_injections",
    "resume_reinstall_publication",
]
