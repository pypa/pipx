from __future__ import annotations

__lazy_modules__ = [
    "locale",
    "packaging.utils",
    "packaging.version",
    "pathlib",
    "pipx.backends",
    "pipx.fanout",
    "pipx.interpreter",
    "pipx.package_specifier",
    "pipx.paths",
    "pipx.requires_python",
    "pipx.subprocess_runner",
    "pipx.util",
    "shlex",
    "tempfile",
    "threading",
    "urllib.parse",
]

import datetime as dt
import locale
import logging
import os
import shlex
from contextlib import contextmanager, suppress
from contextvars import ContextVar
from pathlib import Path
from tempfile import TemporaryDirectory
from threading import RLock
from time import time
from typing import TYPE_CHECKING, Final
from urllib.parse import urlsplit

from packaging.utils import InvalidWheelFilename, parse_wheel_filename
from packaging.version import InvalidVersion, Version

from pipx.animate import animate
from pipx.backends import PIP
from pipx.constants import PIPX_SHARED_PTH, WINDOWS
from pipx.emojis import strtobool
from pipx.fanout import in_turn
from pipx.interpreter import get_default_python, read_pyvenv_cfg
from pipx.package_specifier import (
    absolute_path_pip_args,
    changeable_advice,
    changeable_by_others,
    find_links_locations,
    installer_source_environment,
    without_requirements,
)
from pipx.paths import CTX

from pipx.package_specifier import split_pip_upload_cutoff  # isort: skip
from pipx.requires_python import unsatisfied_by_interpreter
from pipx.subprocess_runner import get_site_packages, private_installer_staging, run_subprocess, subprocess_post_check
from pipx.util import PipxError, get_venv_paths, mkdir_managed, read_pth_file

from pipx.package_specifier import without_editable_pip_args  # isort: skip

if TYPE_CHECKING:
    from collections.abc import Callable, Generator
    from contextvars import Token
    from subprocess import CompletedProcess
    from urllib.parse import SplitResult

    from filelock import BaseFileLock

_LOGGER: Final[logging.Logger] = logging.getLogger(__name__)
#: Age after which the shared libraries are upgraded automatically.
SHARED_LIBS_MAX_AGE_SEC: Final[float] = dt.timedelta(days=30).total_seconds()
#: Name of the environment variable that turns off the automatic upgrade of the shared libraries.
DISABLE_SHARED_LIBS_AUTO_UPGRADE: Final[str] = "PIPX_DISABLE_SHARED_LIBS_AUTO_UPGRADE"
_SKIP_MAINTENANCE: Final[ContextVar[bool]] = ContextVar("skip_maintenance", default=False)
_COOLDOWN_DAYS: Final[ContextVar[int | None]] = ContextVar("cooldown_days", default=None)
# pip 26.2.2 vendors a certifi without the distrusted emSign root CA, see https://github.com/pypa/pipx/issues/2183
_PIP_FLOOR: Final[str] = "26.2.2"


@contextmanager
def skip_shared_libs_maintenance(*, enabled: bool) -> Generator[None, None, None]:
    """Skip the maintenance of the shared libraries for the enclosed block.

    :param enabled: whether to skip the maintenance.
    :yields: nothing, while the enclosed block runs.
    """
    token: Final[Token[bool]] = _SKIP_MAINTENANCE.set(enabled)
    try:
        yield
    finally:
        _SKIP_MAINTENANCE.reset(token)


@contextmanager
def shared_pip_cooldown(days: int | None) -> Generator[None]:
    """Use the given cooldown in days for the pip installs of the shared libraries in the enclosed block.

    :param days: the cooldown in days, or None to use none.
    :yields: nothing, while the enclosed block runs.
    """
    token: Final[Token[int | None]] = _COOLDOWN_DAYS.set(days)
    try:
        yield
    finally:
        _COOLDOWN_DAYS.reset(token)


class _SharedLibs:
    def __init__(self) -> None:
        self._site_packages: dict[Path, list[Path]] = {}
        self._ensurepip_versions: dict[Path, Version | None] = {}
        self._is_valid: bool | None = None
        self._rebuilds = 0
        # fan-out tasks check the validity from several threads while one of them may rebuild the shared venv
        self._lock: Final[RLock] = RLock()
        self.has_been_updated_this_run = False
        self.has_been_logged_this_run = False

    @property
    def needs_upgrade(self) -> bool:
        if self.has_been_updated_this_run:
            return False

        if not self.pip_path.is_file() or self._pip_below_floor():
            return True

        time_since_last_update_sec: Final[float] = time() - self.pip_path.stat().st_mtime
        if not self.has_been_logged_this_run:
            _LOGGER.info(
                "Time since last upgrade of shared libs, in seconds: %.0f. "
                "Upgrade will be run by pipx if greater than %.0f.",
                time_since_last_update_sec,
                SHARED_LIBS_MAX_AGE_SEC,
            )
            self.has_been_logged_this_run = True
        return time_since_last_update_sec > SHARED_LIBS_MAX_AGE_SEC

    @property
    def pip_path(self) -> Path:
        bin_path, _, _ = get_venv_paths(self.root)
        return bin_path / ("pip.exe" if WINDOWS else "pip")

    @property
    def root(self) -> Path:
        return CTX.shared_libs

    def _installed_pip_versions(self, site_packages: list[Path] | None = None) -> list[Version]:
        from importlib.metadata import distributions  # ruff:ignore[import-outside-top-level]  # slows startup

        try:
            locations: Final[list[str]] = [
                str(path) for path in (self.site_packages if site_packages is None else site_packages)
            ]
            return [Version(dist.version) for dist in distributions(name="pip", path=locations)]
        except (InvalidVersion, KeyError, OSError, PipxError, TypeError, UnicodeError):
            return []

    def _pip_below_floor(self, site_packages: list[Path] | None = None) -> bool:
        versions: Final[list[Version]] = self._installed_pip_versions(site_packages)
        return not versions or min(versions) < Version(_PIP_FLOOR)

    @property
    def site_packages(self) -> list[Path]:
        if self.python_path not in self._site_packages:
            self._site_packages[self.python_path] = get_site_packages(self.python_path)

        return self._site_packages[self.python_path]

    @property
    def python_path(self) -> Path:
        _, python_path, _ = get_venv_paths(self.root)
        return python_path

    def create(self, pip_args: list[str], *, verbose: bool) -> None:
        with in_turn(lambda: self._is_valid is True), self._lock, self._maintenance_lock():
            if not self.python_path.is_file():
                self._is_valid = None
            if self.is_valid:
                self._repair_pip_floor(pip_args)
            self._create(pip_args, verbose=verbose)

    def _maintenance_lock(self) -> BaseFileLock:
        from pipx.util import owner_only_file_lock  # ruff:ignore[import-outside-top-level]  # shared setup only

        mkdir_managed(self.root.parent)
        return owner_only_file_lock(self.root.with_name(f".{self.root.name}.lock"))

    @property
    def is_valid(self) -> bool:
        with self._lock:
            if self._is_valid is None:
                self._is_valid = False
                with suppress(PipxError):  # a failed site-packages lookup requires rebuilding shared pip
                    self._is_valid = (
                        self.python_path.is_file()
                        and self._python_supports_pip()
                        and self._base_interpreter_exists(self.python_path)
                        and self.pip_path.is_file()
                        and (self.site_packages[0] / "pip" / "_internal" / "cli" / "main.py").is_file()
                    )
            return self._is_valid

    def _python_supports_pip(self) -> bool:
        if (version := read_pyvenv_cfg(self.root / "pyvenv.cfg").get("version")) is None:
            return True
        try:
            compatible = Version(version) >= Version("3.10")
        except InvalidVersion:
            return True
        if not compatible:
            _LOGGER.info(
                "Shared libraries use Python %s, but pip %s requires Python 3.10 or newer", version, _PIP_FLOOR
            )
        return compatible

    @staticmethod
    def _base_interpreter_exists(python_path: Path) -> bool:
        # on Windows the venv's python.exe is a launcher that finds the base interpreter through pyvenv.cfg, so it
        # stays on disk but cannot start once that interpreter is uninstalled
        if not WINDOWS:
            return True

        # a missing or unreadable pyvenv.cfg gives no evidence against the venv
        if (home := read_pyvenv_cfg(python_path.parent.parent / "pyvenv.cfg").get("home")) and not (
            original_python := Path(home) / "python.exe"
        ).is_file():
            _LOGGER.info("Shared libs venv references a missing Python interpreter: %s", original_python)
            return False
        return True

    def _repair_pip_floor(self, pip_args: list[str]) -> None:
        if self._pip_below_floor():
            if not self._pip_imports():
                self._is_valid = False
                return
            if not self._install_floor_wheel(pip_args):
                # Only use ensurepip's offline upgrade when the bundled version can repair the shared environment.
                bundled_pip: Final[Version | None] = self._bundled_ensurepip_version(self.python_path)
                if bundled_pip is not None and bundled_pip >= Version(_PIP_FLOOR):
                    self._bootstrap_pip()
                    self._remove_setuptools()
            self._require_pip_floor()

    def _bundled_ensurepip_version(self, python_path: Path) -> Version | None:
        if python_path not in self._ensurepip_versions:
            if not python_path.is_file():
                return None
            version: Version | None = None
            with suppress(InvalidVersion, PipxError):
                probe = run_subprocess([python_path, "-I", "-m", "ensurepip", "--version"], log_stderr=False)
                if not probe.returncode:
                    version = Version(probe.stdout.removeprefix("pip ").strip())
            self._ensurepip_versions[python_path] = version
        return self._ensurepip_versions[python_path]

    @staticmethod
    def _python_path_for_site_packages(site_packages: list[Path] | None, python_path: Path) -> Path | None:
        if site_packages is None:
            return python_path
        try:
            purelib: Final[Path] = site_packages[0]
            root: Final[Path] = purelib.parents[1] if WINDOWS else purelib.parents[2]
        except IndexError:
            return None
        return get_venv_paths(root)[1]

    def _pip_imports(self) -> bool:
        return (
            self.python_path.is_file()
            and not run_subprocess(
                [self.python_path, "-c", "from pip._internal.cli.main import main"],
                log_cmd_str="<checking pip's availability>",
                log_stdout=False,
                log_stderr=False,
            ).returncode
        )

    def _install_floor_wheel(self, pip_args: list[str]) -> bool:
        if (wheel := _local_floor_wheel(pip_args)) is None:
            return False
        subprocess_post_check(
            run_subprocess(
                [
                    self.python_path,
                    "-I",
                    "-m",
                    "pip",
                    "--isolated",
                    "--disable-pip-version-check",
                    "install",
                    "--no-index",
                    "--no-deps",
                    "--only-binary=:all:",
                    wheel,
                ],
                env_overrides={"PIP_CONFIG_FILE": os.devnull},
                managed_venv_write=True,
            )
        )
        return True

    def _bootstrap_pip(self) -> None:
        subprocess_post_check(
            run_subprocess([self.python_path, "-m", "ensurepip", "--upgrade", "--default-pip"], managed_venv_write=True)
        )

    def _remove_setuptools(self) -> None:
        if any(self.root.glob("*/site-packages/setuptools")) or any(self.root.glob("*/*/site-packages/setuptools")):
            run_subprocess([self.python_path, "-m", "pip", "--no-input", "uninstall", "-y", "setuptools"])

    def _require_pip_floor(self, site_packages: list[Path] | None = None) -> None:
        versions: Final[list[Version]] = self._installed_pip_versions(site_packages)
        if versions and min(versions) >= Version(_PIP_FLOOR):
            return
        location: Final[Path] = self.root if site_packages is None else site_packages[0]
        if versions:
            requirement: Final[str] = (
                f"Shared pip at {location} is version {min(versions)} and must be at least version {_PIP_FLOOR}."
            )
        else:
            requirement = f"Shared pip at {location} must be at least version {_PIP_FLOOR}."
        msg: str = f"{requirement} Install an updated pip from a trusted local wheel, or select the uv backend."
        python_path: Final[Path | None] = self._python_path_for_site_packages(site_packages, self.python_path)
        bundled_pip: Final[Version | None] = (
            self._bundled_ensurepip_version(python_path) if python_path is not None else None
        )
        if bundled_pip is not None and bundled_pip >= Version(_PIP_FLOOR):
            command: Final[str] = f"{shlex.quote(str(python_path))} -m ensurepip --upgrade --default-pip"
            msg = f"{msg}\nTo repair it with the bundled pip, run:\n  {command}"
            raise PipxError(msg, keep_newlines=True)
        raise PipxError(msg)

    def _create(self, pip_args: list[str], *, verbose: bool, reinstall_pip: bool | None = None) -> None:
        if not self.is_valid:
            from pipx.interpreter import absolute_python_path  # ruff:ignore[import-outside-top-level]  # shared setup only

            python: Final[str] = absolute_python_path(get_default_python())
            if unsatisfied_by_interpreter(">=3.10", python) is not None:
                msg = (
                    "Shared pip requires Python 3.10 or newer. Set PIPX_DEFAULT_PYTHON to a compatible interpreter "
                    "and run pipx upgrade-shared."
                )
                raise PipxError(msg)
            # Run the venv CLI, then print the pip wheel the base interpreter's ensurepip would install, checking the
            # distro wheel directory first as ensurepip does. Debian strips both locations, which prints an empty line.
            script: Final[str] = (
                "import sys, sysconfig, venv; from pathlib import Path; venv.main(sys.argv[1:]); "
                "wheel_dirs = [sysconfig.get_config_var('WHEEL_PKG_DIR'), "
                "Path(sysconfig.get_path('stdlib'), 'ensurepip', '_bundled')]; "
                "wheels = (str(wheel) for folder in wheel_dirs if folder "
                "for wheel in sorted(Path(folder).glob('pip-*.whl'), reverse=True)); "
                "print(next(wheels, ''))"
            )
            with animate("creating shared libraries", do_animation=not verbose):
                create_process: Final[CompletedProcess[str]] = run_subprocess(
                    [python, "-c", script, "--without-pip", "--clear", self.root],
                    run_dir=str(self.root),
                    managed_venv_write=True,
                )
            subprocess_post_check(create_process)
            self._site_packages.clear()
            self._is_valid = None

            should_reinstall_pip: Final[bool] = (
                not shared_libs_auto_upgrade_disabled() if reinstall_pip is None else reinstall_pip
            )
            pip_args = without_editable_pip_args(pip_args)
            # Reinstall pip so OS-vendor patches cannot enter the shared environment. Importing pip straight from the
            # base interpreter's bundled wheel skips the ensurepip install that the reinstall would replace anyway; it
            # goes through PYTHONPATH and -m because pip on Windows refuses to replace itself when started by path.
            if should_reinstall_pip and (bundled_pip := create_process.stdout.strip()):
                try:
                    self._install_pip(
                        pip_args=[*pip_args, "--force-reinstall"], verbose=verbose, raises=True, pythonpath=bundled_pip
                    )
                except PipxError:
                    # keep a working pip so a later offline run can still use the shared venv
                    self._bootstrap_pip()
                    raise
                self._is_valid = True
            else:
                self._bootstrap_pip()
                if should_reinstall_pip:
                    self._install_pip(pip_args=[*pip_args, "--force-reinstall"], verbose=verbose, raises=True)
                else:
                    _LOGGER.info("Skipping the shared pip reinstall because maintenance is disabled")
                    if self._pip_below_floor():
                        self._install_floor_wheel(pip_args)

            # Remove setuptools before the .pth file exposes shared libraries to apps. Python <3.12 ensurepip installs
            # a copy that fails under 3.12+ because the standard library no longer includes distutils.
            self._remove_setuptools()

    def _install_pip(self, *, pip_args: list[str], verbose: bool, raises: bool, pythonpath: str | None = None) -> None:
        pip_args = without_editable_pip_args(pip_args)
        cooldown_days: Final[int | None] = _COOLDOWN_DAYS.get()
        floor_args, has_cutoff = split_pip_upload_cutoff(pip_args)
        # pip before 26.1 rejects --uploaded-prior-to, and a reinstall under a cooldown fails when no release is old
        # enough, so first lay down the oldest pip pipx accepts; the cooldown upgrade then keeps it as a candidate
        if cooldown_days:
            floor_first = pythonpath is not None or "--force-reinstall" in pip_args or self._pip_below_floor()
        else:
            floor_first = has_cutoff and (
                _bundled_pip_lacks_cutoff(pythonpath) if pythonpath is not None else self._pip_below_floor()
            )
        if floor_first:
            self._run_pip_install(
                floor_args, f"pip == {_PIP_FLOOR}", verbose=verbose, raises=raises, pythonpath=pythonpath
            )
            pip_args = [arg for arg in pip_args if arg != "--force-reinstall"]
            floor_args = [arg for arg in floor_args if arg != "--force-reinstall"]
            pythonpath = None
        if cooldown_days:
            pip_args = [*floor_args, "--uploaded-prior-to", f"P{cooldown_days}D"]
        self._run_pip_install(
            pip_args,
            f"pip >= {_PIP_FLOOR}",
            verbose=verbose,
            raises=raises and not (floor_first and cooldown_days),
            pythonpath=pythonpath,
        )

    def _run_pip_install(
        self, pip_args: list[str], requirement: str, *, verbose: bool, raises: bool, pythonpath: str | None
    ) -> None:
        _LOGGER.info("Upgrading shared libraries in %s", self.root)

        # pip runs inside the shared venv, so relative path values such as --cert must not follow that directory
        filtered_pip_args: Final[list[str]] = absolute_path_pip_args(pip_args, Path.cwd())
        if not verbose:
            filtered_pip_args.append("-q")

        try:
            with animate("upgrading shared libraries", do_animation=not verbose):
                upgrade_process: Final[CompletedProcess[str]] = run_subprocess(
                    [
                        self.python_path,
                        "-m",
                        "pip",
                        "--no-input",
                        "--disable-pip-version-check",
                        "install",
                        "--upgrade",
                        *filtered_pip_args,
                        requirement,
                    ],
                    run_dir=str(self.root),
                    env_overrides={**installer_source_environment(PIP), "PYTHONPATH": pythonpath},
                    managed_venv_write=True,
                )
            subprocess_post_check(upgrade_process)

            self.has_been_updated_this_run = True
            self.pip_path.touch()

        except Exception:  # an automatic upgrade that fails must not abort the command that triggered it
            _LOGGER.exception("Failed to upgrade shared libraries", exc_info=not raises)
            if raises:
                raise

    def run_repairing_pip(
        self, run: Callable[[], CompletedProcess[str]], *, pip_args: list[str], verbose: bool
    ) -> CompletedProcess[str]:
        # a failed pip run implicates the shared pip only when pip no longer imports, so ordinary install failures (an
        # unresolvable requirement, a build error) come back untouched
        rebuilds: Final[int] = self._rebuilds
        if (process := run()).returncode and self._rebuild_if_pip_broken(rebuilds, pip_args=pip_args, verbose=verbose):
            return run()
        return process

    def _rebuild_if_pip_broken(self, rebuilds: int, *, pip_args: list[str], verbose: bool) -> bool:
        # under the lock a rebuild holds: pip imports again midway through one, which would pass for an ordinary failure
        with self._lock:
            if self._rebuilds == rebuilds and self._pip_imports():
                return False
        # fan-out tasks fail together on a broken pip; the first in task order rebuilds it and the others retry on
        # that, as when running one after another, instead of each clearing the venv the others are retrying from
        with in_turn(lambda: self._rebuilds != rebuilds), self._lock, self._maintenance_lock():
            # rechecked as another pipx process may have rebuilt it while this one waited for the lock
            if self._rebuilds == rebuilds and not self._pip_imports():
                _LOGGER.warning("pip in the shared libraries at %s does not import, rebuilding them", self.root)
                self._is_valid = False
                with private_installer_staging(None):
                    self._create(without_requirements(pip_args), verbose=verbose)
                self._rebuilds += 1
        return True

    def upgrade(self, *, pip_args: list[str], verbose: bool, raises: bool = False) -> None:
        with in_turn(lambda: self.has_been_updated_this_run), self._lock, self._maintenance_lock():
            self._upgrade(pip_args=pip_args, verbose=verbose, raises=raises)

    def _upgrade(self, *, pip_args: list[str], verbose: bool, raises: bool) -> None:
        if not self.python_path.is_file():
            self._is_valid = None
        if self.is_valid:
            self._repair_pip_floor(pip_args)
        if not self.is_valid:
            self._create(verbose=verbose, pip_args=pip_args, reinstall_pip=True)
            return

        if self.has_been_updated_this_run:
            _LOGGER.info("Already upgraded libraries in %s", self.root)
            return

        self._install_pip(pip_args=pip_args, verbose=verbose, raises=raises)

    def refresh_pth(self, venv_root: Path, purelib: Path) -> None:
        # Validate the shared pip used by an environment before invoking its installer.
        pth: Final[Path] = purelib / PIPX_SHARED_PTH
        if not pth.is_file():
            return
        with self._lock, self._maintenance_lock():
            if self.python_path.is_file() and self.is_valid:
                self._require_pip_floor()
                write_shared_pth(venv_root, purelib)
                return
            # The app can still import pip if the launcher was removed or the configured shared directory changed.
            try:
                lines: Final[list[str]] = read_pth_file(pth).splitlines()
            except FileNotFoundError:
                return
            except (OSError, UnicodeError) as error:
                msg = f"Cannot read the shared pip path in {pth}."
                raise PipxError(msg) from error
            locations: Final[list[Path]] = [
                path
                for line in lines
                if line
                and not line.startswith(("#", "import ", "import\t"))
                and ((path := purelib / line.rstrip()) / "pip" / "__init__.py").is_file()
            ]
            if locations:
                self._require_pip_floor(locations)


#: The shared libraries that pipx's environments use.
SHARED_LIBS: Final[_SharedLibs] = _SharedLibs()


def _bundled_pip_lacks_cutoff(pythonpath: str) -> bool:
    try:
        _, version, _, _ = parse_wheel_filename(Path(pythonpath).name)
    except InvalidWheelFilename:
        return True
    return version < Version("26.1")


def _local_floor_wheel(pip_args: list[str]) -> Path | None:
    candidates: Final[list[tuple[Version, Path]]] = []
    floor: Final[Version] = Version(_PIP_FLOOR)
    for source in find_links_locations(pip_args):
        if (path := _local_find_links_path(source)) is None or changeable_by_others(path) is not None:
            continue
        for wheel in path.glob("pip-*.whl") if path.is_dir() else (path,):
            if wheel.is_file() and not wheel.is_symlink() and changeable_by_others(wheel) is None:
                with suppress(InvalidWheelFilename):
                    name, version, _, tags = parse_wheel_filename(wheel.name)
                    if name == "pip" and version >= floor and any(str(tag) == "py3-none-any" for tag in tags):
                        candidates.append((version, wheel))
    return min(candidates)[1] if candidates else None


def _local_find_links_path(source: str) -> Path | None:
    path = Path(source)
    if not path.is_absolute():
        try:
            url: Final[SplitResult] = urlsplit(source)
            if url.scheme == "file" and url.netloc in {"", "localhost"} and not (url.query or url.fragment):
                from urllib.request import url2pathname  # ruff:ignore[import-outside-top-level]  # imports HTTP clients

                path = Path(url2pathname(url.path))
            elif url.scheme:
                return None
        except (OSError, ValueError):
            return None
    if path.drive.startswith("\\\\"):
        return None
    try:
        resolved: Final[Path] = path.resolve()
    except (OSError, RuntimeError, ValueError):
        return None
    return None if resolved.drive.startswith("\\\\") else resolved


def write_shared_pth(venv_root: Path, purelib: Path) -> None:
    """Point an environment at the shared libraries, in the encoding its Python reads ``.pth`` files with.

    :param venv_root: the environment to point at the shared libraries.
    :param purelib: the environment's site-packages directory.
    :raises PipxError: when site-packages is outside the environment or another account can change it.
    """
    directory: Final[Path] = purelib.resolve()
    if not purelib.is_absolute() or not directory.is_relative_to(venv_root.resolve()):
        msg = f"Cannot write the shared pip path in {purelib}."
        raise PipxError(msg)
    if (location := changeable_by_others(directory)) is not None:
        msg = f"Cannot write the shared pip path in {purelib}. {changeable_advice(location)}"
        raise PipxError(msg)
    data: Final[bytes] = "".join(f"{path}\n" for path in SHARED_LIBS.site_packages).encode(_pth_encoding(venv_root))
    pth: Final[Path] = directory / PIPX_SHARED_PTH
    # an older pipx may have written the right paths in an encoding the environment's Python cannot read
    if not pth.is_symlink() and pth.is_file() and pth.read_bytes() == data:
        return
    with TemporaryDirectory(dir=directory) as temporary:
        staged: Final[Path] = Path(temporary) / PIPX_SHARED_PTH
        staged.write_bytes(data)
        staged.replace(pth)


def _pth_encoding(venv_root: Path) -> str:
    config: Final[dict[str, str]] = read_pyvenv_cfg(venv_root / "pyvenv.cfg")
    try:
        release: Final[tuple[int, ...]] = Version(config.get("version") or config.get("version_info", "")).release
    except InvalidVersion:
        return "utf-8"
    # site decodes .pth files as UTF-8 first since 3.12.4 and only in the locale encoding before; on 3.10 that encoding
    # follows UTF-8 mode, which an app gets from the PYTHONUTF8 it inherits, not from the mode pipx runs in
    if release >= (3, 12, 4) or (release < (3, 11) and os.environ.get("PYTHONUTF8") == "1"):
        return "utf-8"
    return locale.getencoding()


def shared_libs_auto_upgrade_disabled() -> bool:
    """Return whether the automatic upgrade of the shared libraries is turned off.

    :returns: whether it is turned off, by the enclosed block or by its environment variable.
    """
    return _SKIP_MAINTENANCE.get() or strtobool(os.getenv(DISABLE_SHARED_LIBS_AUTO_UPGRADE, "0"))


__all__ = [
    "DISABLE_SHARED_LIBS_AUTO_UPGRADE",
    "SHARED_LIBS",
    "SHARED_LIBS_MAX_AGE_SEC",
    "shared_libs_auto_upgrade_disabled",
    "shared_pip_cooldown",
    "skip_shared_libs_maintenance",
    "write_shared_pth",
]
