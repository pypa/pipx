from __future__ import annotations

__lazy_modules__ = [
    "functools",
    "graphlib",
    "packaging.requirements",
    "packaging.utils",
    "packaging.version",
    "pathlib",
    "pipx.package_specifier",
    "pipx.redact",
    "pipx.replay_provenance",
    "pipx.replay_wheels",
    "pipx.script",
    "pipx.util",
    "tempfile",
    "urllib.parse",
]

from contextlib import ExitStack, contextmanager
from contextvars import ContextVar
from dataclasses import dataclass, field, replace
from functools import partial
from graphlib import CycleError, TopologicalSorter
from pathlib import Path
from tempfile import TemporaryDirectory
from typing import TYPE_CHECKING, Final
from urllib.parse import unquote, urlsplit

from packaging.requirements import InvalidRequirement, Requirement
from packaging.utils import InvalidName, InvalidWheelFilename, canonicalize_name, parse_wheel_filename
from packaging.version import InvalidVersion, Version

from pipx.package_specifier import (
    drop_main_editable,
    get_extras,
    source_without_extras,
    valid_pypi_name,
    with_installer_options,
)
from pipx.redact import has_url_credentials
from pipx.replay_provenance import restore_replay_provenance
from pipx.replay_wheels import check_replay_wheel_transport, materialize_replay_wheel, select_replay_wheel
from pipx.script import installable_script, is_script_spec, script_installer_args, validate_script_install
from pipx.util import PipxError

if TYPE_CHECKING:
    from collections.abc import Generator, Iterable

    from pipx.commands.reinstall import RebuildPublication
    from pipx.commands.transaction import VenvBackup
    from pipx.options import InstallOptions
    from pipx.pipx_metadata_file import PackageInfo
    from pipx.result import OutputMessage
    from pipx.venv import Venv


@dataclass(frozen=True, slots=True)
class ReplaySource:
    """A recorded injection with the effective arguments for this replay.

    :param name: the distribution name.
    :param spec: the recorded requirement or source.
    :param pip_args: the effective installer arguments.
    :param cooldown_days: the minimum age of a release.
    :param pinned_record: the record whose installed version must be preserved.
    :param expected_apps: the recorded command names of a script wheel.
    :param preferred_version: the release to try first when restoring an unpinned injection.
    """

    name: str
    spec: str
    pip_args: list[str]
    cooldown_days: int | None
    pinned_record: PackageInfo | None = None
    expected_apps: tuple[str, ...] = ()
    preferred_version: str | None = None


_REPLAY_SOURCES: Final[ContextVar[_ReplaySources | None]] = ContextVar("replay_sources", default=None)


@contextmanager
def bind_replay_sources(
    root: Path,
    sources: Iterable[ReplaySource],
    lock_file: Path | None,
    *,
    keep_installed: frozenset[str] | None = None,
    main_record: PackageInfo | None = None,
) -> Generator[None]:
    """Bind each recorded injection to its selected source throughout an environment rebuild.

    :param root: the destination environment.
    :param sources: the selected packages.
    :param lock_file: the environment lock, if present.
    :param keep_installed: previously installed operands in a live inject batch, or None during a rebuild.
    :param main_record: the snapshot record for the main package, including its pin.
    :yields: the scope of the temporary artifact constraints.
    :raises PipxError: when a locked environment also records injections.
    """
    if not (records := tuple(sources)):
        yield
        return
    if lock_file is not None:
        msg = (
            f"Cannot replay injections into locked environment {root.name}. Add them to {lock_file} and regenerate it."
        )
        raise PipxError(msg)
    with TemporaryDirectory(prefix="pipx-sources-") as directory, ExitStack() as stack:
        state = _ReplaySources(
            root=root,
            directory=Path(directory),
            sources=records,
            keep_installed=keep_installed,
            main_record=main_record,
            stack=stack,
            shared_source=keep_installed is not None
            and _shared_registry_policy(records, keep_installed=keep_installed),
        )
        token = _REPLAY_SOURCES.set(state)
        try:
            yield
            if keep_installed is None:
                _restore_source_provenance(state)
        finally:
            _REPLAY_SOURCES.reset(token)


def _shared_registry_policy(sources: tuple[ReplaySource, ...], *, keep_installed: frozenset[str] = frozenset()) -> bool:
    first = sources[0]
    return all(
        not is_script_spec(source.spec)
        and valid_pypi_name(source.spec) is not None
        and source.pip_args == first.pip_args
        and source.cooldown_days == first.cooldown_days
        and (source.pinned_record is None or canonicalize_name(source.name) in keep_installed)
        for source in sources
    )


def _restore_source_provenance(state: _ReplaySources, *, target: str | None = None) -> None:
    if state.venv is None or not state.artifacts.selections:
        return
    sources = (*state.preinstall_wheels, *state.sources)
    originals: Final[dict[str, str]] = {
        canonicalize_name(source.name): source.spec
        for source in ((*sources, state.main) if state.main is not None else sources)
    }
    for (_, _, name), selection in state.artifacts.selections.items():
        if state.keep_installed is not None and name in state.keep_installed and name != target:
            continue
        if restore_replay_provenance(state.venv, name, originals[name], selection) and target is not None:
            state.artifacts.normalized.add(name)
    if target is None:
        state.artifacts.selections.clear()


@dataclass(frozen=True, slots=True, kw_only=True)
class _ReplayArtifacts:
    selections: dict[tuple[int, int, str], str] = field(default_factory=dict)
    normalized: set[str] = field(default_factory=set)


@dataclass(slots=True, kw_only=True)  # simplint: ignore[dataclass-frozen]  # tracks the active build
class _ReplaySources:
    root: Path
    directory: Path
    sources: tuple[ReplaySource, ...]
    keep_installed: frozenset[str] | None
    main_record: PackageInfo | None
    stack: ExitStack
    venv: Venv | None = None
    private: bool = False
    main: ReplaySource | None = None
    preinstall_wheels: tuple[ReplaySource, ...] = ()
    shared_source: bool = False
    artifacts: _ReplayArtifacts = field(default_factory=_ReplayArtifacts)


def prepare_replay_sources(venv: Venv, main: ReplaySource, preinstalls: list[str] | None) -> list[str]:
    """Set the main source before resolving any recorded preinstalls or injections.

    :param venv: the destination environment.
    :param main: the source of its main package.
    :param preinstalls: the packages to install before the main package.
    :returns: the preinstall operands in their recorded order.
    :raises PipxError: when preinstalls and managed packages specify different sources for the same name.
    """
    state = _REPLAY_SOURCES.get()
    if state is None or state.root != venv.root:
        return preinstalls or []
    state.main = (
        replace(main, pinned_record=state.main_record) if state.main_record and state.main_record.pinned else main
    )
    # Registry requirements using an identical resolver policy can be solved together, including source-only releases.
    state.shared_source = not preinstalls and _shared_registry_policy((state.main, *state.sources))
    preinstall_args = drop_main_editable(main.pip_args)
    wheels = {
        spec: replace(main, name=name, spec=spec, pip_args=preinstall_args, expected_apps=())
        for spec in preinstalls or ()
        if (name := _preinstall_wheel_name(spec)) is not None
    }
    managed: Final[dict[str, str]] = {canonicalize_name(source.name): source.spec for source in (*state.sources, main)}
    for source in wheels.values():
        if managed.setdefault(source.name, source.spec) != source.spec:
            msg = f"Conflicting preinstall and replay sources for {source.name}."
            raise PipxError(msg)
    state.preinstall_wheels = tuple(wheels.values())
    if not state.shared_source:
        replay_source_args(venv, None, main.pip_args)
        named = {
            name: replace(main, name=name, spec=spec, pip_args=preinstall_args, expected_apps=())
            for spec in preinstalls or ()
            if (name := valid_pypi_name(spec)) is not None
        }
        _stage_replay_dependencies(venv, state, named)
    return [replay_target_spec(venv, wheels[spec].name, spec) if spec in wheels else spec for spec in preinstalls or ()]


def _preinstall_wheel_name(spec: str) -> str | None:
    source = source_without_extras(spec)
    try:
        url = Requirement(source).url
    except InvalidRequirement:
        url = source
    if url is None:
        return None
    filename = Path(url).name if Path(url).is_absolute() else unquote(urlsplit(url).path.rsplit("/", 1)[-1])
    if not filename.lower().endswith(".whl"):
        return None
    try:
        return parse_wheel_filename(filename)[0]
    except InvalidWheelFilename as error:
        raise PipxError(str(error)) from error


def replay_source_args(
    venv: Venv, target: str | None, pip_args: list[str], *, transport: list[str] | None = None
) -> list[str]:
    """Constrain runtime and isolated build dependencies before either installer resolves them.

    :param venv: the destination environment.
    :param target: the explicitly installed package, or None for preinstall.
    :param pip_args: the arguments for this installer invocation.
    :param transport: source and connection settings before pipx added transient arguments.
    :returns: the installer arguments with the active constraints.
    """
    state = _REPLAY_SOURCES.get()
    if state is None or state.root != venv.root:
        return pip_args
    selected: Final[str | None] = canonicalize_name(target) if target is not None else None
    interpreter = venv.python_path.stat()
    connection: Final[list[str]] = pip_args if transport is None else transport
    lines: list[str] = []
    sources = (*state.preinstall_wheels, *state.sources)
    for source in (*sources, state.main) if state.main is not None else sources:
        name, requirement = _replay_requirement(source)
        if state.shared_source:
            specifier = Requirement(requirement).specifier
            selection = f"{name}{specifier}" if specifier else ""
        else:
            key = (interpreter.st_dev, interpreter.st_ino, name)
            selection = _selected_source(venv, state, source, key, requirement, connection)
        if selection and name != selected:
            lines.append(selection)
    if not lines:
        return pip_args
    path: Final[Path] = state.directory / f"{selected or 'preinstall'}.constraints"
    path.write_text("".join(f"{line}\n" for line in lines), encoding="utf-8")
    options: Final[list[str]] = ["--constraint", str(path), "--build-constraint", str(path)]
    protected = state.artifacts.normalized.union(state.keep_installed or ())
    if venv.backend_name == "uv" and (exclude := protected - {selected}):
        # uv would reinstall an existing index distribution to record the constrained wheel as its direct URL.
        excluded: Final[Path] = state.directory / "installed.txt"
        excluded.write_text("".join(f"{name}\n" for name in sorted(exclude)), encoding="utf-8")
        options.extend(["--excludes", str(excluded)])
    return with_installer_options(pip_args, options)


def _replay_requirement(source: ReplaySource) -> tuple[str, str]:
    try:
        name = canonicalize_name(source.name, validate=True)
    except InvalidName as error:
        msg = f"Cannot restore an injection without a valid distribution name: {source.name!r}."
        raise PipxError(msg) from error
    if source.pinned_record is not None and valid_pypi_name(source.spec) is not None:
        _, version = _recorded_version(source.pinned_record)
        requirement = Requirement(source.spec)
        requirement.specifier &= f"==={version}"
        return name, str(requirement)
    return name, source.spec


def _recorded_version(package: PackageInfo) -> tuple[str, Version]:
    try:
        name: Final[str] = canonicalize_name(package.package or "", validate=True)
        version: Final[Version] = Version(package.package_version or "")
    except (InvalidName, InvalidVersion) as error:
        msg = f"Cannot constrain a package without a valid name and installed version: {package.package!r}."
        raise PipxError(msg) from error
    return name, version


def _selected_source(  # ruff:ignore[too-many-arguments,too-many-positional-arguments]  # the consumer and the source have distinct installer policies
    venv: Venv,
    state: _ReplaySources,
    source: ReplaySource,
    key: tuple[int, int, str],
    requirement: str,
    transport: list[str],
) -> str:
    state.venv = venv
    if key not in state.artifacts.selections:
        if is_script_spec(source.spec):
            state.private |= validate_script_install(source.spec, source.pip_args)
            wheel = state.stack.enter_context(
                installable_script(key[-1], source.spec, source.expected_apps, directory=state.directory)
            )
            state.artifacts.selections[key] = f"{key[-1]} @ {Path(wheel).as_uri()}"
        else:
            state.artifacts.selections[key] = replay_source_constraint(venv, source, requirement, state.directory)
    selection = state.artifacts.selections[key]
    url = Requirement(selection).url or ""
    if urlsplit(url).path.lower().endswith(".whl"):
        check_replay_wheel_transport(url, source.pip_args, transport)
    return selection


def replay_source_constraint(venv: Venv, source: ReplaySource, spec: str, directory: Path) -> str:
    """Return a resolver constraint that binds the selected distribution to a concrete source.

    :param venv: the destination environment.
    :param source: the recorded source and installer settings.
    :param spec: the requirement with the effective version restriction.
    :param directory: the private directory for the selected artifact.
    :returns: the bound direct requirement.
    :raises PipxError: when the source cannot be represented safely.
    """
    name: Final[str] = canonicalize_name(source.name, validate=True)
    if valid_pypi_name(spec) is not None:
        url = select_replay_wheel(
            venv, spec, source.pip_args, source.cooldown_days, directory, preferred_version=source.preferred_version
        )
    else:
        raw: Final[str] = source_without_extras(spec)
        try:
            requirement = Requirement(raw)
        except InvalidRequirement:
            url = raw
        else:
            url = requirement.url or raw
        if Path(url).is_absolute():
            url = Path(url).as_uri()
        if not urlsplit(url).scheme or any(c.isspace() for c in url) or "${" in url:
            msg = f"Cannot constrain the recorded source for {name}. Use an explicit wheel URL or local wheel path."
            raise PipxError(msg)
        if has_url_credentials(url):
            msg = f"Use a credential helper or a local wheel to restore {name} without credentials in its artifact URL."
            raise PipxError(msg)
        if urlsplit(url).path.lower().endswith(".whl"):
            url = materialize_replay_wheel(venv, name, url, source.pip_args, directory)
    return f"{name} @ {url}"


def _stage_replay_dependencies(venv: Venv, state: _ReplaySources, named_preinstalls: dict[str, ReplaySource]) -> None:
    from pipx.venv_inspect import (  # ruff:ignore[import-outside-top-level]  # inspection imports Venv metadata
        fetch_info_in_venv,
        get_distributions_by_name,
        get_package_dependencies,
    )

    interpreter = venv.python_path.stat()
    wheels: dict[str, ReplaySource] = {}
    for source in (*state.preinstall_wheels, *state.sources):
        name, _ = _replay_requirement(source)
        selection = state.artifacts.selections.get((interpreter.st_dev, interpreter.st_ino, name))
        if selection is not None and urlsplit(Requirement(selection).url or "").path.lower().endswith(".whl"):
            args = replay_source_args(venv, name, source.pip_args)
            venv.install_unmanaged_packages(
                [selection],
                with_installer_options(args, ["--force-reinstall", "--no-deps"]),
                source.cooldown_days,
                package_name=name,
            )
            wheels[name] = source
    if not wheels:
        return
    paths, environment, _ = fetch_info_in_venv(venv.installer_python)
    dependencies: dict[str, set[str]] = {}
    pending = list(wheels)
    while pending:
        distributions = get_distributions_by_name(paths)
        for name in pending:
            dependencies[name] = {
                canonicalize_name(requirement.name)
                for requirement in get_package_dependencies(
                    distributions[name], get_extras(wheels[name].spec), environment
                )
            }
        needed = set().union(*(dependencies[name] for name in pending))
        pending = [name for name in named_preinstalls if name in needed and name not in wheels]
        for name in pending:
            source = named_preinstalls[name]
            # The recorded preinstall may select an sdist. Let its own installer choose the release.
            venv.upgrade_package_no_metadata(
                source.spec, with_installer_options(source.pip_args, ["--no-deps"]), source.cooldown_days
            )
            wheels[name] = source
    dependencies = {name: requires & wheels.keys() for name, requires in dependencies.items()}
    try:
        order = tuple(TopologicalSorter(dependencies).static_order())
    except CycleError:
        # All cycle members are already installed from their own wheels. The resolver checks their requirements.
        order = tuple(wheels)
    for name in order:
        source = wheels[name]
        venv.install_unmanaged_packages(
            [replay_target_spec(venv, name, source.spec)],
            replay_source_args(venv, name, source.pip_args),
            source.cooldown_days,
            package_name=name,
        )


def replay_target_spec(venv: Venv, name: str, spec: str) -> str:
    """Use the selected wheel when installing a bound target, keeping its original requirement in pipx metadata.

    :param venv: the destination environment.
    :param name: the distribution to install.
    :param spec: its installable package requirement.
    :returns: the selected wheel requirement or the original spec.
    """
    state = _REPLAY_SOURCES.get()
    if state is None or state.root != venv.root or state.shared_source:
        return spec
    interpreter = venv.python_path.stat()
    line = state.artifacts.selections.get((interpreter.st_dev, interpreter.st_ino, canonicalize_name(name)))
    if line is None or not urlsplit(Requirement(line).url or "").path.lower().endswith(".whl"):
        return spec
    requirement = Requirement(line)
    requirement.extras = get_extras(spec)
    return str(requirement)


@contextmanager
def replay_installer_args(venv: Venv, pip_args: list[str], *, source: str | None = None) -> Generator[list[str]]:
    """Protect every installer that can select a private script wheel.

    :param venv: the destination environment.
    :param pip_args: the requested installer options.
    :param source: the target requirement when installing a package.
    :yields: the effective options while installer staging is active.
    """
    state = _REPLAY_SOURCES.get()
    with script_installer_args(
        source,
        venv.root,
        pip_args,
        uv=venv.backend_name == "uv",
        private=bool(state and state.root == venv.root and state.private),
    ) as args:
        yield args


@contextmanager
def preserve_injection_sources(venv: Venv, target: str, *, enabled: bool) -> Generator[Path | None]:
    """Keep managed packages at their installed source while resolving another injection.

    :param venv: the environment receiving the injection.
    :param target: the distribution the installer may replace.
    :param enabled: whether this installation injects into an existing environment.
    :yields: the constraint file for other managed packages, or None.
    :raises PipxError: when the installer replaces another managed distribution.
    """
    if not enabled:
        yield None
        return
    name: Final[str] = canonicalize_name(target)
    protected: Final[dict[str, PackageInfo]] = {
        key: record for key, record in venv.package_metadata.items() if canonicalize_name(key) != name
    }
    before: Final[dict[Path, tuple[int, int, int]]] = venv.distribution_records(protected)
    with pinned_constraints((), installed=protected.values()) as constraints:
        yield constraints
    # Version constraints alone cannot distinguish artifacts built from different sources.
    if before != venv.distribution_records(protected):
        msg = f"Installing {target} replaced another managed package in {venv.name}."
        raise PipxError(msg)


@contextmanager
def pinned_constraints(
    packages: Iterable[PackageInfo], *, installed: Iterable[PackageInfo] = ()
) -> Generator[Path | None]:
    """Provide temporary resolver constraints for named pins.

    :param packages: packages already restored or being restored from their recorded sources.
    :param installed: managed distributions that must keep their installed versions during injection.
    :yields: a constraints file for the selected versions, or None.
    :raises PipxError: when a pinned record lacks a valid name or installed version.
    """
    versions: Final[set[tuple[str, Version]]] = {
        _recorded_version(package)
        for package in packages
        if package.pinned and valid_pypi_name(package.package_or_url or "") is not None
    }
    versions.update(_recorded_version(package) for package in installed)
    if not versions:
        yield None
        return

    with TemporaryDirectory(prefix="pipx-replay-") as directory:
        path: Final[Path] = Path(directory) / "constraints.txt"
        # A plain equality can also match a version with a local suffix.
        path.write_text("".join(f"{name}==={version}\n" for name, version in sorted(versions)), encoding="utf-8")
        yield path


def verify_injection_dependencies(venv: Venv) -> None:
    """Check the dependency requirements of every managed package after an injection.

    :param venv: the environment before publication.
    :raises PipxError: when an installed version fails a requirement.
    """
    for name, record in venv.package_metadata.items():
        venv.get_venv_metadata_for_package(name, get_extras(record.package_or_url or name), pin_versions={})


def finish_injection_operand(venv: Venv, target: str) -> None:
    """Restore the sources installed by a batch operand before its environment backup is discarded.

    :param venv: the environment containing the completed operand and its dependencies.
    :param target: the explicitly installed distribution.
    """
    if (state := _REPLAY_SOURCES.get()) is not None and state.root == venv.root and state.keep_installed is not None:
        _restore_source_provenance(state, target=canonicalize_name(target))


def verify_replayed_pins(venv: Venv, packages: Iterable[PackageInfo], *, validate_python: bool = False) -> None:
    """Validate the replay and record the packages' final resources before publication.

    :param venv: the environment just built.
    :param packages: the package records being replayed.
    :param validate_python: validate Python requirements after changing interpreters.
    :raises PipxError: when a pin, dependency or expected application is missing or incompatible.
    """
    from pipx.commands.common import validate_expected_apps  # ruff:ignore[import-outside-top-level]  # also imports Venv

    if (state := _REPLAY_SOURCES.get()) is not None and state.root == venv.root:
        _restore_source_provenance(state)
    installed_records: Final[dict[str, PackageInfo]] = venv.package_metadata
    pinned_records: Final[set[str]] = {
        canonicalize_name(name) for name, package in installed_records.items() if package.pinned
    }
    pins: Final[set[tuple[str, Version]]] = {_recorded_version(package) for package in packages if package.pinned}
    for name, expected in sorted(pins):
        installed: Final[str | None] = venv.get_venv_metadata_for_package(name, set()).package_version
        try:
            installed_version = str(Version(installed or ""))
        except InvalidVersion:
            installed_version = ""
        if installed_version != str(expected) or name not in pinned_records:
            msg = f"Restoring the pin for {name} in {venv.name} requires {expected}; installed version is {installed}."
            raise PipxError(msg)
    expected_versions: Final[dict[str, str]] = {name: str(version) for name, version in pins}
    for name, record in installed_records.items():
        if record.package_or_url is not None:
            inspected = venv.update_package_metadata(
                name,
                record.package_or_url,
                record.pip_args,
                exposure=record.exposure,
                is_main_package=name == venv.main_package_name,
                pin_versions=expected_versions,
            )
            if validate_python and inspected.unsupported_python is not None:
                msg = f"Cannot restore {name} in {venv.name}: it needs Python {inspected.unsupported_python}."
                raise PipxError(msg)
            validate_expected_apps(venv, name, record.expected_apps)


def add_replay_constraints(pip_args: list[str], constraints: Path | None) -> None:
    """Put the transient resolver constraint before any positional separator.

    :param pip_args: the arguments for this installation.
    :param constraints: the file of pinned versions, if any.
    """
    if constraints is not None:
        pip_args[:] = with_installer_options(pip_args, ["--constraint", str(constraints)])


@contextmanager
def publish_pinned_snapshot(
    venv_dir: Path, options: InstallOptions, *, enabled: bool
) -> Generator[list[OutputMessage] | None]:
    """Publish the validated snapshot in order and keep its journal available for retry.

    :param venv_dir: the target environment.
    :param options: the snapshot's exposure directories and replacement policy.
    :param enabled: whether this snapshot restores pins or injections.
    :yields: publication messages, or None when publication is immediate.
    """
    if not enabled:
        yield None
        return
    from pipx.commands.common import defer_post_install_actions  # ruff:ignore[import-outside-top-level]  # also imports Venv
    from pipx.commands.reinstall import RebuildPublication  # ruff:ignore[import-outside-top-level]  # imports this module
    from pipx.commands.transaction import find_reinstall_backup, preserve_venv, recover_reinstall  # ruff:ignore[import-outside-top-level]  # imports Venv
    from pipx.trash import rmdir  # ruff:ignore[import-outside-top-level]  # used only in a failed replay
    from pipx.venv import Venv  # ruff:ignore[import-outside-top-level]  # imports this module

    recover_reinstall(venv_dir)
    existed: Final[bool] = venv_dir.exists()
    if existed and not options.existing.force and any(venv_dir.iterdir()):
        yield None
        return
    publication: Final[RebuildPublication] = (
        RebuildPublication.capture(Venv(venv_dir), options.local_bin_dir, options.local_man_dir)
        if existed
        else RebuildPublication(local_bin_dir=options.local_bin_dir, local_man_dir=options.local_man_dir, resources={})
    )
    # A fresh environment starts with an empty backup to hold its publication journal.
    venv_dir.mkdir(parents=True, exist_ok=True)
    try:
        with (
            preserve_venv(venv_dir, enabled=True, recoverable=True) as backup,
            defer_post_install_actions(
                enabled=True,
                before_publish=partial(
                    _commit_snapshot_publication, publication, backup, venv_dir, force=options.existing.force
                ),
            ) as messages,
        ):
            yield messages
    except (Exception, KeyboardInterrupt):
        if not existed and find_reinstall_backup(venv_dir) is None:
            rmdir(venv_dir)
        raise


def _commit_snapshot_publication(
    publication: RebuildPublication, backup: VenvBackup, venv_dir: Path, names: list[str], *, force: bool
) -> None:
    from pipx.venv import Venv  # ruff:ignore[import-outside-top-level]  # imports this module

    rebuilt: Final[Venv] = Venv(venv_dir)
    packages: Final[list[str]] = names if rebuilt.pipx_metadata.exposure_enabled else []
    publication.commit(backup, rebuilt, packages, force_packages=set(packages) if force else set())


__all__ = [
    "ReplaySource",
    "add_replay_constraints",
    "bind_replay_sources",
    "finish_injection_operand",
    "pinned_constraints",
    "prepare_replay_sources",
    "preserve_injection_sources",
    "publish_pinned_snapshot",
    "replay_installer_args",
    "replay_source_args",
    "replay_source_constraint",
    "replay_target_spec",
    "verify_injection_dependencies",
    "verify_replayed_pins",
]
