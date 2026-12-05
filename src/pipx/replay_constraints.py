from __future__ import annotations

__lazy_modules__ = [
    "functools",
    "packaging.utils",
    "packaging.version",
    "pathlib",
    "pipx.package_specifier",
    "pipx.util",
    "tempfile",
]

from contextlib import contextmanager
from functools import partial
from pathlib import Path
from tempfile import TemporaryDirectory
from typing import TYPE_CHECKING, Final

from packaging.utils import InvalidName, canonicalize_name
from packaging.version import InvalidVersion, Version

from pipx.package_specifier import get_extras, valid_pypi_name, with_installer_options
from pipx.util import PipxError

if TYPE_CHECKING:
    from collections.abc import Generator, Iterable

    from pipx.commands.reinstall import RebuildPublication
    from pipx.commands.transaction import VenvBackup
    from pipx.options import InstallOptions
    from pipx.pipx_metadata_file import PackageInfo
    from pipx.result import OutputMessage
    from pipx.venv import Venv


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


def _recorded_version(package: PackageInfo) -> tuple[str, Version]:
    try:
        name: Final[str] = canonicalize_name(package.package or "", validate=True)
        version: Final[Version] = Version(package.package_version or "")
    except (InvalidName, InvalidVersion) as error:
        msg = f"Cannot constrain a package without a valid name and installed version: {package.package!r}."
        raise PipxError(msg) from error
    return name, version


def verify_injection_dependencies(venv: Venv) -> None:
    """Check the dependency requirements of every managed package after an injection.

    :param venv: the environment before publication.
    :raises PipxError: when an installed version fails a requirement.
    """
    for name, record in venv.package_metadata.items():
        venv.get_venv_metadata_for_package(name, get_extras(record.package_or_url or name), pin_versions={})


def verify_replayed_pins(venv: Venv, packages: Iterable[PackageInfo], *, validate_python: bool = False) -> None:
    """Validate the replay and record the packages' final resources before publication.

    :param venv: the environment just built.
    :param packages: the package records being replayed.
    :param validate_python: validate Python requirements after changing interpreters.
    :raises PipxError: when a pin, dependency or expected application is missing or incompatible.
    """
    from pipx.commands.common import validate_expected_apps  # ruff:ignore[import-outside-top-level]  # also imports Venv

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
    "add_replay_constraints",
    "pinned_constraints",
    "preserve_injection_sources",
    "publish_pinned_snapshot",
    "verify_injection_dependencies",
    "verify_replayed_pins",
]
