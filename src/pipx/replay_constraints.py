from __future__ import annotations

__lazy_modules__ = [
    "packaging.utils",
    "packaging.version",
    "pathlib",
    "pipx.package_specifier",
    "pipx.util",
    "tempfile",
]

from contextlib import contextmanager
from pathlib import Path
from tempfile import TemporaryDirectory
from typing import TYPE_CHECKING, Final

from packaging.utils import InvalidName, canonicalize_name
from packaging.version import InvalidVersion, Version

from pipx.package_specifier import valid_pypi_name
from pipx.util import PipxError

if TYPE_CHECKING:
    from collections.abc import Generator, Iterable

    from pipx.pipx_metadata_file import PackageInfo
    from pipx.result import OutputMessage
    from pipx.venv import Venv


@contextmanager
def pinned_constraints(packages: Iterable[PackageInfo]) -> Generator[Path | None]:
    """Provide temporary resolver constraints for named pins.

    :param packages: packages already restored or being restored from their recorded sources.
    :yields: a constraints file for pinned named requirements, or None.
    :raises PipxError: when a pinned record lacks a valid name or installed version.
    """
    versions: Final[set[tuple[str, Version]]] = {
        _recorded_version(package)
        for package in packages
        if package.pinned and valid_pypi_name(package.package_or_url or "") is not None
    }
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
        msg = f"Cannot restore a pin without a valid package name and installed version: {package.package!r}."
        raise PipxError(msg) from error
    return name, version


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
        separator: Final[int] = pip_args.index("--") if "--" in pip_args else len(pip_args)
        pip_args[separator:separator] = ["--constraint", str(constraints)]


@contextmanager
def publish_pinned_snapshot(venv_dir: Path, *, enabled: bool, replacing: bool) -> Generator[list[OutputMessage] | None]:
    """Wait for pinned packages before publishing a restored snapshot's resources.

    :param venv_dir: the target environment.
    :param enabled: whether this snapshot restores pinned packages.
    :param replacing: whether the caller may replace an existing environment.
    :yields: publication messages, or None when publication is immediate.
    """
    if not enabled:
        yield None
        return
    from pipx.commands.common import defer_post_install_actions  # ruff:ignore[import-outside-top-level]  # also imports Venv
    from pipx.commands.transaction import preserve_venv  # ruff:ignore[import-outside-top-level]  # also imports Venv
    from pipx.trash import rmdir  # ruff:ignore[import-outside-top-level]  # used only in a failed replay

    existed: Final[bool] = venv_dir.exists()
    with defer_post_install_actions(enabled=True) as messages:
        try:
            with preserve_venv(venv_dir, enabled=existed and replacing):
                yield messages
        except (Exception, KeyboardInterrupt):  # failures during replay need to leave the target available for retry
            if not existed:
                rmdir(venv_dir)
            raise


__all__ = [
    "add_replay_constraints",
    "pinned_constraints",
    "publish_pinned_snapshot",
    "verify_replayed_pins",
]
