from __future__ import annotations

from pipx.constants import EXIT_CODE_OK, WINDOWS, ExitCode

__lazy_modules__ = [
    "collections",
    "contextlib",
    "hashlib",
    "packaging.requirements",
    "packaging.utils",
    "pathlib",
    "pipx.commands.common",
    "pipx.commands.expose",
    "pipx.commands.install",
    "pipx.commands.transaction",
    "pipx.commands.uninstall",
    "pipx.fanout",
    "pipx.options",
    "pipx.package_specifier",
    "pipx.pipx_metadata_file",
    "pipx.redact",
    "pipx.util",
    "shutil",
    "subprocess",
    "tempfile",
    "tomllib",
]

import stat
import subprocess
import tomllib
from collections import Counter
from contextlib import suppress
from dataclasses import dataclass, replace
from datetime import date, datetime, time
from hashlib import file_digest
from pathlib import Path
from shutil import copy2
from tempfile import TemporaryDirectory
from typing import TYPE_CHECKING, Final, TypeAlias

from packaging.requirements import InvalidRequirement, Requirement
from packaging.utils import canonicalize_name

from pipx.commands.common import force_replaces_only
from pipx.commands.expose import expose
from pipx.commands.install import install
from pipx.commands.transaction import missing_reinstall_venvs, recover_reinstall
from pipx.commands.uninstall import uninstall
from pipx.fanout import uninterrupted
from pipx.options import EnvironmentOptions, ExistingOptions, ExposureOptions, InstallOptions, RecordOptions
from pipx.package_specifier import changeable_by_others, trusted_recorded_pip_args, trusted_recorded_preinstall_packages
from pipx.pipx_metadata_file import PipxMetadata
from pipx.redact import redact_url_credentials
from pipx.result import (
    OperationData,
    OperationError,
    OperationResult,
    OutputLevel,
    OutputMessage,
    OutputStream,
)
from pipx.util import PipxError, which_on_path

if TYPE_CHECKING:
    from typing import TypeIs

    from filelock import BaseFileLock

    from pipx.commands.install import InstallData
    from pipx.options import SyncOptions
    from pipx.venv import VenvContainer


def sync_manifest(
    manifest_file: Path, venv_container: VenvContainer, options: SyncOptions
) -> OperationResult[ManifestData]:
    """Install and update the tools that a manifest declares.

    :param manifest_file: the manifest that declares the environments to sync.
    :param venv_container: the container of the environments.
    :param options: the options of the sync.
    :returns: the result listing the synced environments and the failures.
    """
    manifest: Final[_Manifest] = _load_manifest(manifest_file, require_locks=True)
    failures: Final[list[_FailedTool]] = []
    messages: Final[list[OutputMessage]] = []
    synced: Final[list[str]] = []
    for tool in manifest.tools:
        requested: Final[Path] = venv_container.get_venv_dir(tool.environment)
        with venv_container.venv_lock(requested) as venv_lock:
            try:
                venv_dir: Final[Path] = recover_reinstall(requested)
                state: Final[_VenvState] = _read_venv_state(venv_dir)
            except PipxError as error:
                failures.append(
                    _FailedTool(
                        environment=tool.environment, error=error.raw_message, backend_output=error.backend_output
                    )
                )
                messages.append(OutputMessage(text=str(error), stream=OutputStream.STDERR, level=OutputLevel.ERROR))
                continue
            if state.existed and state.recorded.main_package.pinned:
                messages.append(
                    OutputMessage(
                        text=f"Skipping pinned environment {tool.environment}. Unpin it in this store to sync it.",
                        stream=OutputStream.STDERR,
                        notice=True,
                    )
                )
                continue
            install_error: Final[PipxError | None] = _install_tool(tool, options, venv_dir, venv_lock, state)
            if install_error is not None:
                failures.append(
                    _FailedTool(
                        environment=tool.environment,
                        error=install_error.raw_message,
                        backend_output=install_error.backend_output,
                    )
                )
                messages.append(
                    OutputMessage(text=str(install_error), stream=OutputStream.STDERR, level=OutputLevel.ERROR)
                )
            else:
                synced.append(tool.environment)
                # A previously hidden environment may still have injections to expose.
                if state.existed and tool.expose:
                    expose(venv_dir, options.local_bin_dir, options.local_man_dir, verbose=options.verbose)

    errors: Final[list[OperationError]] = [
        OperationError(
            code="manifest_sync_failed",
            message=failure.error,
            environment=failure.environment,
            backend_output=failure.backend_output,
        )
        for failure in failures
    ]
    succeeded = bool(synced)
    if options.prune and not errors:
        succeeded |= _prune_environments(manifest, venv_container, options, messages, errors)
    return OperationResult(
        command=("manifest", "sync"),
        data=ManifestData(environments=tuple(synced), locks=()),
        messages=tuple(messages),
        exit_code=ExitCode(1) if errors else EXIT_CODE_OK,
        errors=tuple(errors),
        succeeded=succeeded,
    )


def _load_manifest(manifest_file: Path, *, require_locks: bool) -> _Manifest:
    manifest_path: Final[Path] = manifest_file.expanduser().absolute()
    if not require_locks:
        _require_protected_path(manifest_path)
    path: Final[Path] = manifest_path.resolve()
    try:
        text: Final[str] = path.read_bytes().decode()
        # tomllib rejects the byte order mark that Windows PowerShell 5.1 writes for UTF-8.
        data: Final[dict[str, _TomlValue]] = tomllib.loads(text.removeprefix("\ufeff"))
    except FileNotFoundError as error:
        msg = f"Manifest does not exist: {path}"
        raise PipxError(msg) from error
    except (OSError, UnicodeDecodeError, tomllib.TOMLDecodeError) as error:
        msg = f"Cannot read manifest {path}: {error}"
        raise PipxError(msg) from error
    # nab parses the manifest itself and rejects the mark
    if not require_locks and text.startswith("\ufeff"):
        msg = f"nab cannot read a manifest that starts with a byte order mark. Save {path} without it."
        raise PipxError(msg)

    groups, tool_data = _parse_manifest_tables(data)

    tools: Final[list[_ManifestTool]] = []
    for environment, group in groups.items():
        if not isinstance(group, list) or len(group) != 1 or not isinstance(package := group[0], str):
            msg = f"Dependency group {environment} must contain one package requirement."
            raise PipxError(msg)
        if not isinstance(values := tool_data.get(environment, {}), dict):
            msg = f"Manifest tool {environment} must be a table."
            raise PipxError(msg)
        tools.append(_parse_tool(environment, package, values, path.parent, require_locks=require_locks))
    lock_file_counts: Final[Counter[Path]] = Counter(tool.lock_file for tool in tools if tool.lock_file is not None)
    if duplicates := sorted(lock_file for lock_file, count in lock_file_counts.items() if count > 1):
        msg = f"Lock files must be unique per tool: {', '.join(map(str, duplicates))}"
        raise PipxError(msg)
    return _Manifest(path=path, tools=tuple(tools))


def _require_protected_path(path: Path) -> None:
    if (location := changeable_by_others(path)) is not None:
        msg = f"Cannot write manifest locks: another account can change {location}."
        raise PipxError(msg)


def _parse_manifest_tables(
    data: dict[str, _TomlValue],
) -> tuple[dict[str, _TomlValue], dict[str, _TomlValue]]:
    if unknown := sorted(set(data) - {"project", "dependency-groups", "tool"}):
        msg = f"Unknown manifest {'table' if len(unknown) == 1 else 'tables'}: {', '.join(unknown)}"
        raise PipxError(msg)
    if not isinstance(project := data.get("project"), dict):
        msg = "Manifest project must be a table."
        raise PipxError(msg)
    _validate_project(project)
    if not isinstance(groups := data.get("dependency-groups"), dict) or not groups:
        msg = "Manifest dependency-groups must be a non-empty table."
        raise PipxError(msg)
    if not isinstance(tool_table := data.get("tool"), dict):
        msg = "Manifest tool must be a table."
        raise PipxError(msg)
    if unknown := sorted(set(tool_table) - {"pipx", "nab"}):
        msg = f"Unknown manifest tool {'table' if len(unknown) == 1 else 'tables'}: {', '.join(unknown)}"
        raise PipxError(msg)
    if (nab_data := tool_table.get("nab")) is not None and not isinstance(nab_data, dict):
        msg = "Manifest tool.nab must be a table."
        raise PipxError(msg)
    return groups, _parse_pipx_table(tool_table, groups)


def _validate_project(data: dict[str, _TomlValue]) -> None:
    if unknown := sorted(set(data) - {"name", "version", "dependencies", "requires-python"}):
        msg = f"Unknown manifest project {'key' if len(unknown) == 1 else 'keys'}: {', '.join(unknown)}"
        raise PipxError(msg)
    if not isinstance(data.get("name"), str) or not isinstance(data.get("version"), str):
        msg = "Manifest project requires string name and version values."
        raise PipxError(msg)
    if data.get("dependencies") != []:
        msg = "Manifest project dependencies must be empty; declare tools in dependency-groups."
        raise PipxError(msg)
    if (requires_python := data.get("requires-python")) is not None and not isinstance(requires_python, str):
        msg = "Manifest project requires-python must be a string."
        raise PipxError(msg)


def _parse_pipx_table(
    tool_table: dict[str, _TomlValue],
    groups: dict[str, _TomlValue],
) -> dict[str, _TomlValue]:
    if not isinstance(pipx_data := tool_table.get("pipx"), dict):
        msg = "Manifest tool.pipx must be a table."
        raise PipxError(msg)
    if unknown := sorted(set(pipx_data) - {"version", "tools"}):
        msg = f"Unknown tool.pipx {'key' if len(unknown) == 1 else 'keys'}: {', '.join(unknown)}"
        raise PipxError(msg)
    manifest_version: Final[str] = "1.0"
    if pipx_data.get("version") != manifest_version:
        msg = f'Manifest version must be "{manifest_version}".'
        raise PipxError(msg)
    if not isinstance(tool_data := pipx_data.get("tools", {}), dict):
        msg = "Manifest tool.pipx.tools must be a table."
        raise PipxError(msg)
    if unknown := sorted(set(tool_data) - set(groups)):
        msg = f"Missing dependency groups for manifest tools: {', '.join(unknown)}"
        raise PipxError(msg)
    return tool_data


def _parse_tool(
    environment: str,
    package: str,
    data: dict[str, _TomlValue],
    manifest_dir: Path,
    *,
    require_locks: bool,
) -> _ManifestTool:
    if environment != canonicalize_name(environment):
        msg = f"Manifest tool name must be normalized: {environment}"
        raise PipxError(msg)
    if unknown := sorted(
        set(data) - {"suffix", "apps", "include-dependencies", "include-resources-from", "expose", "lock"}
    ):
        msg = f"Unknown {'key' if len(unknown) == 1 else 'keys'} for manifest tool {environment}: {', '.join(unknown)}"
        raise PipxError(msg)
    package_name: Final[str] = _parse_package(environment, package)
    if not isinstance(suffix := data.get("suffix", ""), str):
        msg = f"Manifest tool {environment} suffix must be a string."
        raise PipxError(msg)
    if environment != canonicalize_name(f"{package_name}{suffix}"):
        msg = f"Manifest tool {environment} must match package {package_name} and suffix {suffix!r}."
        raise PipxError(msg)
    if not isinstance(include_dependencies := data.get("include-dependencies", False), bool):
        msg = f"Manifest tool {environment} include-dependencies must be a boolean."
        raise PipxError(msg)
    include_resources_from: Final[tuple[str, ...]] = _parse_include_resources_from(environment, data)
    if include_dependencies and include_resources_from:
        msg = f"Manifest tool {environment} cannot combine include-dependencies with include-resources-from."
        raise PipxError(msg)
    if not isinstance(expose_resources := data.get("expose", True), bool):
        msg = f"Manifest tool {environment} expose must be a boolean."
        raise PipxError(msg)

    return _ManifestTool(
        environment=environment,
        package=package,
        package_name=package_name,
        suffix=suffix,
        apps=_parse_apps(environment, data),
        include_dependencies=include_dependencies,
        include_resources_from=include_resources_from,
        expose=expose_resources,
        lock_file=_parse_lock_file(environment, data, manifest_dir, require_locks=require_locks),
    )


def _parse_package(environment: str, package: str) -> str:
    try:
        requirement: Final[Requirement] = Requirement(package)
    except InvalidRequirement:
        msg = f"Manifest tool {environment} has an invalid package requirement: {redact_url_credentials(package)}"
        # packaging quotes the requirement in its message, so chaining it would log the credentials with the traceback
        raise PipxError(msg) from None
    if requirement.marker is not None:
        msg = f"Manifest tool {environment} cannot use an environment marker."
        raise PipxError(msg)
    return canonicalize_name(requirement.name)


def _parse_include_resources_from(environment: str, data: dict[str, _TomlValue]) -> tuple[str, ...]:
    if not _is_non_empty_strings(packages := data.get("include-resources-from", [])):
        msg = f"Manifest tool {environment} include-resources-from must be non-empty strings."
        raise PipxError(msg)
    included: Final[tuple[str, ...]] = tuple(canonicalize_name(package) for package in packages)
    if len(included) != len(set(included)):
        msg = f"Manifest tool {environment} include-resources-from must be unique."
        raise PipxError(msg)
    return included


def _is_non_empty_strings(value: object) -> TypeIs[list[str]]:
    return isinstance(value, list) and all(isinstance(item, str) and item for item in value)


@dataclass(frozen=True, slots=True, kw_only=True)
class _ManifestTool:
    environment: str
    package: str
    package_name: str
    suffix: str
    apps: tuple[str, ...]
    include_dependencies: bool
    include_resources_from: tuple[str, ...]
    expose: bool
    lock_file: Path | None


def _parse_apps(environment: str, data: dict[str, _TomlValue]) -> tuple[str, ...]:
    if not _is_non_empty_strings(apps := data.get("apps", [])):
        msg = f"Manifest tool {environment} apps must be non-empty strings."
        raise PipxError(msg)
    if len(apps) != len(set(apps)):
        msg = f"Manifest tool {environment} apps must be unique."
        raise PipxError(msg)
    return tuple(apps)


def _parse_lock_file(
    environment: str,
    data: dict[str, _TomlValue],
    manifest_dir: Path,
    *,
    require_locks: bool,
) -> Path | None:
    if (lock_value := data.get("lock")) is None:
        return None
    if not isinstance(lock_value, str):
        msg = f"Manifest tool {environment} lock must be a path string."
        raise PipxError(msg)
    # joining onto the manifest directory keeps an absolute lock path as it is
    declared: Final[Path] = manifest_dir / Path(lock_value).expanduser()
    if not require_locks:
        _require_protected_path(declared)
    lock_file: Final[Path] = declared.resolve()
    if not require_locks:
        _require_protected_path(lock_file.parent)
    if lock_file.name != "pylock.toml" and not (
        lock_file.name.startswith("pylock.")
        and lock_file.name.endswith(".toml")
        and bool(lock_name := lock_file.name.removeprefix("pylock.").removesuffix(".toml"))
        and "." not in lock_name
    ):
        msg = f"Manifest tool {environment} lock must be named pylock.toml or pylock.<name>.toml."
        raise PipxError(msg)
    if require_locks and not lock_file.is_file():
        msg = f"Lock file does not exist for manifest tool {environment}: {lock_file}"
        raise PipxError(msg)
    return lock_file


@dataclass(frozen=True, slots=True, kw_only=True)
class _Manifest:
    path: Path
    tools: tuple[_ManifestTool, ...]


def _read_venv_state(venv_dir: Path) -> _VenvState:
    existed: Final[bool] = venv_dir.is_dir() and any(venv_dir.iterdir())
    recorded: Final[PipxMetadata] = PipxMetadata(venv_dir)
    if existed:
        recorded.require_source("updating")
    return _VenvState(existed=existed, recorded=recorded)


@dataclass(frozen=True, slots=True, kw_only=True)
class _VenvState:
    existed: bool
    recorded: PipxMetadata


@dataclass(frozen=True, slots=True, kw_only=True)
class _FailedTool:
    environment: str
    error: str
    backend_output: str


def _install_tool(
    tool: _ManifestTool,
    options: SyncOptions,
    venv_dir: Path,
    venv_lock: BaseFileLock,
    state: _VenvState,
) -> PipxError | None:
    try:
        preinstall_packages: Final[list[str]] = (
            trusted_recorded_preinstall_packages(state.recorded.main_package.preinstall_packages, venv_dir)
            if tool.lock_file is None
            else []
        )
        # Force the package rebuild without claiming resources already present at its destinations.
        with force_replaces_only(()):
            outcome: Final[OperationResult[InstallData]] = install(
                venv_dir,
                [tool.package_name],
                [tool.package],
                InstallOptions(
                    local_bin_dir=options.local_bin_dir,
                    local_man_dir=options.local_man_dir,
                    environment=EnvironmentOptions(
                        python=options.python,
                        venv_args=state.recorded.venv_args,
                        preinstall_packages=preinstall_packages,
                    ),
                    existing=ExistingOptions(force=state.existed, preserve=True),
                    pip_args=trusted_recorded_pip_args(state.recorded.main_package.pip_args, venv_dir),
                    verbose=options.verbose,
                    exposure=ExposureOptions(
                        include_dependencies=tool.include_dependencies,
                        include_resources_from=tool.include_resources_from,
                        suffix=tool.suffix,
                    ),
                    record=RecordOptions(
                        expected_apps=tool.apps,
                        replace_expected_apps=True,
                        lock_file=tool.lock_file,
                        replace_lock=True,
                        exposure_enabled=tool.expose,
                    ),
                    backend=options.backend,
                    emit_output=False,
                ),
                venv_lock=venv_lock,
            )
    except PipxError as error:
        return error
    # install returns a failed result rather than raising when it does not render, so check both
    return outcome.errors[0].to_error() if outcome.errors else None


def _prune_environments(
    manifest: _Manifest,
    venv_container: VenvContainer,
    options: SyncOptions,
    messages: list[OutputMessage],
    errors: list[OperationError],
) -> bool:
    removed = False
    declared: Final[set[str]] = {tool.environment for tool in manifest.tools}
    for venv_dir in sorted(set(venv_container.iter_venv_dirs()) | missing_reinstall_venvs()):
        if canonicalize_name(venv_dir.name) in declared:
            continue
        try:
            with venv_container.venv_lock(venv_dir):
                result = uninstall(venv_dir, options.local_bin_dir, options.local_man_dir, verbose=options.verbose)
        except (OSError, PipxError) as error:
            reason = error.raw_message if isinstance(error, PipxError) else str(error)
            message = f"Failed to remove environment {venv_dir}: {reason}"
            errors.append(
                OperationError(code="environment_uninstall_failed", message=message, environment=venv_dir.name)
            )
            messages.append(OutputMessage(text=message, stream=OutputStream.STDERR, level=OutputLevel.ERROR))
        else:
            messages.extend(result.messages)
            errors.extend(result.errors)
            removed |= bool(result.data.packages)
    return removed


@dataclass(frozen=True, slots=True, kw_only=True)
class ManifestData(OperationData):
    """Result data of the manifest commands.

    :ivar environments: the names of the environments that were synced.
    :ivar locks: the lock files that were written.
    """

    environments: tuple[str, ...]
    locks: tuple[str, ...]


_TomlValue: TypeAlias = str | int | float | bool | datetime | date | time | list["_TomlValue"] | dict[str, "_TomlValue"]


def lock_manifest(manifest_file: Path) -> OperationResult[ManifestData]:
    """Write the lock files of the tools that a manifest declares.

    :param manifest_file: the manifest that declares the lock files to write.
    :returns: the result listing the lock files that were written.
    :raises PipxError: when the manifest declares no lock files, a lock file is outside the manifest directory, the nab
        command is missing or the locks cannot be written.
    """
    manifest: Final[_Manifest] = _load_manifest(manifest_file, require_locks=False)
    if not any(tool.lock_file is not None for tool in manifest.tools):
        msg = "The manifest does not declare any lock files."
        raise PipxError(msg)
    if outside := sorted(
        str(tool.lock_file)
        for tool in manifest.tools
        if tool.lock_file is not None and not tool.lock_file.is_relative_to(manifest.path.parent)
    ):
        msg = f"Manifest lock files must be inside the manifest directory {manifest.path.parent}: {', '.join(outside)}"
        raise PipxError(msg)
    if not (nab := which_on_path("nab")):
        msg = "The nab command is required. Install it with `pipx install nab`."
        raise PipxError(msg)
    try:
        locked: Final[list[str]] = _generate_locks(manifest, nab)
    except OSError as error:
        msg = f"Cannot write manifest locks: {error}"
        raise PipxError(msg) from error
    return OperationResult(
        command=("manifest", "lock"),
        data=ManifestData(environments=(), locks=tuple(locked)),
        messages=tuple(OutputMessage(text=f"locked {lock_file}") for lock_file in locked),
    )


def _generate_locks(manifest: _Manifest, nab: str) -> list[str]:
    previous_versions: Final[dict[Path, _LockVersion | None]] = {
        tool.lock_file: _lock_identity(tool.lock_file) for tool in manifest.tools if tool.lock_file is not None
    }
    with TemporaryDirectory(prefix=".pipx-lock-", dir=manifest.path.parent) as temporary_dir:
        generated: Final[list[_GeneratedLock]] = []
        for tool in manifest.tools:
            if tool.lock_file is None:
                continue
            tool_dir: Final[Path] = Path(temporary_dir) / tool.environment
            tool_dir.mkdir()
            generated_lock = tool_dir / tool.lock_file.name
            previous = previous_versions[tool.lock_file]
            _check_lock_version(tool.lock_file, previous)
            if previous is not None:
                copy2(tool.lock_file, generated_lock)
            if subprocess.run(
                [
                    nab,
                    "lock",
                    str(manifest.path),
                    "--groups",
                    tool.environment,
                    # nab marks every group member with `"<group>" in dependency_groups`, and an installer selects
                    # no groups unless the lock names one as its default, so without this the lock installs nothing
                    "--project-default-group",
                    tool.environment,
                    "--output",
                    str(generated_lock),
                ],
                check=False,
                cwd=manifest.path.parent,
            ).returncode:
                msg = f"nab failed to lock {tool.environment}."
                raise PipxError(msg)
            if generated_lock.is_symlink() or not generated_lock.is_file():
                msg = f"nab did not create {generated_lock.name} for {tool.environment}."
                raise PipxError(msg)
            generated.append(_GeneratedLock(source=generated_lock, destination=tool.lock_file, previous=previous))

        backups_dir: Final[Path] = Path(temporary_dir) / ".previous"
        backups_dir.mkdir()
        # Finish publishing or restoring the set before handling an interrupt.
        with uninterrupted():
            return _publish_locks(generated, backups_dir)


def _lock_identity(path: Path) -> _LockVersion | None:
    try:
        return _LockVersion.read(path)
    except FileNotFoundError:
        return None


@dataclass(frozen=True, slots=True, kw_only=True)
class _LockVersion:
    device: int
    inode: int
    changed: int
    modified: int
    size: int
    mode: int

    @classmethod
    def read(cls, path: Path) -> _LockVersion:
        status = path.lstat()
        if not stat.S_ISREG(status.st_mode):
            msg = f"Cannot write manifest locks: {path} must be a regular file."
            raise PipxError(msg)
        return cls(
            device=status.st_dev,
            inode=status.st_ino,
            changed=status.st_ctime_ns,
            modified=status.st_mtime_ns,
            size=status.st_size,
            mode=status.st_mode,
        )


def _check_lock_version(path: Path, expected: _LockVersion | None) -> None:
    if _lock_identity(path) != expected:
        msg = f"Cannot write manifest locks: {path} changed during resolution."
        raise PipxError(msg)


@dataclass(frozen=True, slots=True, kw_only=True)
class _GeneratedLock:
    source: Path
    destination: Path
    previous: _LockVersion | None

    def publish(self, backup: Path) -> _PublishedLock:
        _require_protected_path(self.destination.parent)
        _check_lock_version(self.destination, self.previous)
        _create_lock_directory(self.destination.parent)
        if self.previous is not None:
            # Readers must see the previous lock until its replacement is ready.
            copy2(self.destination, backup)
        if not WINDOWS:
            self.source.chmod((self.previous.mode if self.previous is not None else self.source.stat().st_mode) & 0o755)
        published = _PublishedLock(
            destination=self.destination,
            version=_LockVersion.read(self.source),
            digest=_lock_digest(self.source),
            backup=backup if self.previous is not None else None,
        )
        _check_lock_version(self.destination, self.previous)
        self.source.replace(self.destination)
        return published


def _create_lock_directory(path: Path) -> None:
    if not path.is_dir():
        _create_lock_directory(path.parent)
        path.mkdir(mode=0o755, exist_ok=True)


@dataclass(frozen=True, slots=True, kw_only=True)
class _PublishedLock:
    destination: Path
    version: _LockVersion
    digest: bytes
    backup: Path | None

    def restore(self) -> None:
        _require_protected_path(self.destination.parent)
        current = _lock_identity(self.destination)
        # POSIX rename changes ctime even when the file contents and permissions stay the same.
        if (
            current is None
            or replace(current, changed=self.version.changed) != self.version
            or _lock_digest(self.destination) != self.digest
            or _lock_identity(self.destination) != current
        ):
            return
        if self.backup is not None:
            self.backup.replace(self.destination)
        else:
            self.destination.unlink()


def _lock_digest(path: Path) -> bytes:
    with path.open("rb") as file:
        return file_digest(file, "sha256").digest()


def _publish_locks(generated: list[_GeneratedLock], backups_dir: Path) -> list[str]:
    applied: Final[list[_PublishedLock]] = []
    try:
        for index, lock in enumerate(generated):
            applied.append(lock.publish(backups_dir / str(index)))
    except (OSError, PipxError):
        for published in reversed(applied):
            with suppress(OSError, PipxError):
                published.restore()
        raise
    return [str(lock.destination) for lock in generated]


__all__ = [
    "ManifestData",
    "lock_manifest",
    "sync_manifest",
]
