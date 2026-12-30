from __future__ import annotations

from pipx.animate import animate
from pipx.constants import MACOS, PIPX_SHARED_PTH, WINDOWS, ExitCode
from pipx.emojis import HAZARD

__lazy_modules__ = [
    "dataclasses",
    "packaging.utils",
    "pathlib",
    "pipx.backends",
    "pipx.backends.pip",
    "pipx.backends.registry",
    "pipx.interpreter",
    "pipx.package_specifier",
    "pipx.pipx_metadata_file",
    "pipx.redact",
    "pipx.requires_python",
    "pipx.script",
    "pipx.shared_libs",
    "pipx.subprocess_runner",
    "pipx.trash",
    "pipx.util",
    "pipx.wrap",
    "shlex",
]

import logging
import shlex
import stat
import sys
import time
from contextlib import contextmanager, suppress
from dataclasses import replace
from pathlib import Path
from typing import TYPE_CHECKING, Final, NamedTuple, NoReturn

if TYPE_CHECKING:
    from collections.abc import Collection, Generator, Iterable, Iterator, Mapping, Sequence
    from importlib.metadata import Distribution, EntryPoint
    from os import stat_result
    from subprocess import CompletedProcess

    from filelock import BaseFileLock
    from packaging.utils import NormalizedName

    from pipx.backends import Backend, OutdatedPackage
    from pipx.result import JsonValue
    from pipx.venv_inspect import VenvMetadata

from packaging.utils import InvalidName, canonicalize_name
from packaging.version import Version

from pipx.backends import UV
from pipx.backends.pip import subprocess_post_check_handle_pip_error
from pipx.backends.registry import (
    assert_not_pip_under_uv,
    env_default_backend,
    get_backend,
    resolve_backend_name,
)
from pipx.interpreter import absolute_python_path, get_default_python, recordable_interpreter
from pipx.options import DEFAULT_BACKEND_OPTIONS, BackendOptions, ExposureOptions
from pipx.package_specifier import (
    absolute_path_pip_args,
    assert_single_pip_cutoff,
    fix_package_name,
    get_extras,
    local_project_name,
    package_spec_satisfied,
    parse_specifier_for_install,
    parse_specifier_for_metadata,
    private_group,
    recordable_pip_args,
    replace_index_options,
    source_without_extras,
    valid_pypi_name,
    validate_wheel_source_name,
    with_editable_pip_args,
    with_installer_options,
    without_editable_pip_args,
    without_requirements,
)
from pipx.pipx_metadata_file import PackageInfo, PipxMetadata
from pipx.redact import redact_url_credentials
from pipx.requires_python import IncompatiblePythonError, rejected_constraint
from pipx.script import installable_script, local_script, script_installer_args
from pipx.shared_libs import (
    DISABLE_SHARED_LIBS_AUTO_UPGRADE,
    SHARED_LIBS,
    shared_libs_auto_upgrade_disabled,
)
from pipx.subprocess_runner import as_displayed, exec_app, get_site_packages, subprocess_post_check
from pipx.trash import rmdir
from pipx.util import (
    InstalledNameMismatchError,
    PipxError,
    full_package_description,
    get_venv_paths,
    mkdir_managed,
    owner_only_file_lock,
    read_pth_file,
    which_on_path,
)
from pipx.wrap import pipx_wrap

_LOGGER: Final[logging.Logger] = logging.getLogger(__name__)
_VCS_PREFIXES: Final[tuple[str, ...]] = ("bzr+", "git+", "hg+", "svn+")
_BACKEND_METADATA_VERSION: Final[Version] = Version("0.6")

# keyed on the full path so a global and a user venv of one name stay apart; kept for the session because
# `upgrade-all --backend uv` over many pip-backed venvs would otherwise repeat the multi-line warning for each
_BACKEND_OVERRIDE_WARNED: Final[set[str]] = set()
#: Prefix reserved for backups staged on the environment filesystem.
RESTORE_STAGE_PREFIX: Final[str] = ".pipx-restore-"


def reset_backend_override_warnings() -> None:
    """Clear the record of the backend overrides that were already warned about."""
    # test-only: production callers never reset this
    _BACKEND_OVERRIDE_WARNED.clear()


class VenvContainer:
    """The directory that holds the virtual environments of pipx.

    :param root: the directory of the environments.
    """

    def __init__(self, root: Path) -> None:
        self._root: Final[Path] = root

    def __repr__(self) -> str:
        return f"VenvContainer({str(self._root)!r})"

    def __str__(self) -> str:
        return str(self._root)

    def iter_venv_dirs(self) -> Generator[Path, None, None]:
        """Return the directories of the environments that exist.

        :yields: the environment directories, empty when the root does not exist.
        """
        if self._root.is_dir():
            yield from (
                entry
                for entry in self._root.iterdir()
                if not entry.name.startswith(RESTORE_STAGE_PREFIX) and entry.is_dir()
            )

    def get_venv_dir(self, package_name: str) -> Path:
        """Return the directory of the environment of a package.

        :param package_name: the package whose environment directory is wanted, by its name.
        :returns: the directory of the environment.
        :raises PipxError: when the name is a path rather than a package name.
        """
        venv_dir: Final[Path] = self._root.joinpath(canonicalize_name(package_name))
        # an empty name is the store itself, a separator reaches into another venv and an absolute path leaves the store
        if venv_dir.parent != self._root:
            msg = f"Invalid environment name {package_name!r}. Expected the name of a package, not a path."
            raise PipxError(msg)
        return venv_dir

    def iter_locked_venv_dirs(
        self, venv_dirs: Iterable[Path], *, allow_permission_error: bool = False
    ) -> Generator[Path, None, None]:
        """Lock each of the given environments in turn and yield those that could be locked.

        :param venv_dirs: the directories of the environments to lock.
        :param allow_permission_error: yield an environment whose lock cannot be taken without holding it, rather than
            raising.
        :yields: the locked directories, each held until the next one is yielded.
        """
        for venv_dir in venv_dirs:
            with self.locked_venv_dir(venv_dir, allow_permission_error=allow_permission_error):
                if venv_dir.is_dir():
                    yield venv_dir

    @contextmanager
    def locked_venv_dir(self, venv_dir: Path, *, allow_permission_error: bool = False) -> Generator[None]:
        """Hold the lock of an environment while the enclosed block runs.

        :param venv_dir: the directory of the environment.
        :param allow_permission_error: run without the lock when it cannot be taken, rather than raising; inspecting a
            shared installation must not need write access to its store.
        :yields: nothing, while the lock is held or, when allowed, while it could not be taken.
        """
        try:
            lock: Final[BaseFileLock] = self.venv_lock(venv_dir)
            lock.acquire()
        except PermissionError:
            if not allow_permission_error:
                raise
            yield
            return

        try:
            yield
        finally:
            lock.release()

    def venv_lock(self, venv_dir: Path) -> BaseFileLock:
        """Return the lock of an environment, shared between pipx processes.

        :param venv_dir: the directory of the environment.
        :returns: the lock, which is not yet held.
        """
        mkdir_managed(self._root)
        return owner_only_file_lock(self._root / f".{canonicalize_name(venv_dir.name)}.lock")


class Venv:  # ruff:ignore[too-many-public-methods]  # single facade over a pipx-managed virtual environment; splitting would scatter its state
    """A pipx-managed virtual environment, and the facade over its package operations.

    :param path: the directory of the environment.
    :param verbose: show the output of the installer.
    :param python: the Python interpreter of the environment, or None for the default.
    :param backend: the backend that installs packages into the environment.
    :ivar root: the directory of the environment.
    :ivar python_path: the interpreter of the environment.
    :ivar bin_path: the directory of the app launchers.
    :ivar man_path: the directory of the man pages.
    :ivar pipx_metadata: the metadata record of the environment.
    :ivar do_animation: whether the progress spinner animates.
    """

    def __init__(
        self,
        path: Path,
        *,
        verbose: bool = False,
        python: str | None = None,
        backend: BackendOptions = DEFAULT_BACKEND_OPTIONS,
    ) -> None:
        self.root: Final[Path] = path
        self.python = python or get_default_python()
        self.bin_path, self.python_path, self.man_path = get_venv_paths(self.root)
        self.pipx_metadata: Final[PipxMetadata] = PipxMetadata(venv_dir=path)
        self.verbose = verbose
        self.do_animation: Final[bool] = not verbose
        self._existing: Final[bool] = self.root.is_dir() and next(self.root.iterdir(), None) is not None
        # a directory without a readable record (an install that failed before writing it) has no backend to keep
        recorded: Final[bool] = self._existing and self.pipx_metadata.read_metadata_version is not None
        self._backend: Final[_ChosenBackend] = self._resolve_backend(
            root=self.root,
            existing=recorded,
            metadata_backend=self.pipx_metadata.backend if recorded else None,
            cli_backend=backend.cli,
            env_backend=backend.env,
        )
        self._site_packages: list[Path] | None = None
        self._uses_shared_libs_cache: bool | None = None

    @staticmethod
    def _resolve_backend(
        *,
        root: Path,
        existing: bool,
        metadata_backend: str | None,
        cli_backend: str | None,
        env_backend: str | None,
    ) -> _ChosenBackend:
        # an existing venv keeps its recorded backend, since `uv pip install` into a pip-backed venv leaves it
        # inconsistent; `pipx reinstall NAME --backend X` is the supported switch
        if existing and cli_backend is not None and cli_backend != metadata_backend:
            if (warning_key := str(root)) not in _BACKEND_OVERRIDE_WARNED:
                _BACKEND_OVERRIDE_WARNED.add(warning_key)
                _LOGGER.warning(
                    pipx_wrap(
                        f"""
                        {HAZARD}  Ignoring --backend={cli_backend} for existing venv {root.name!r}
                        (recorded backend is {metadata_backend!r}). Run
                        `pipx reinstall {root.name} --backend {cli_backend}` to flip the venv.
                        """,
                        subsequent_indent=" " * 4,
                        stream=sys.stderr,
                    )
                )
            cli_backend = None
        # callers constructing a Venv directly do not pass env_backend; reading PIPX_DEFAULT_BACKEND keeps auto-detect
        # from overriding a backend the user already chose through the environment
        if env_backend is None:
            env_backend = env_default_backend()
        name, source = resolve_backend_name(
            cli_value=cli_backend, env_value=env_backend, metadata_value=metadata_backend
        )
        return _ChosenBackend(name=name, source=source)

    @property
    def backend_source(self) -> str:
        """Where the backend was chosen from, such as the command line or the environment."""
        return self._backend.source

    def check_upgrade_shared_libs(self, *, verbose: bool, pip_args: list[str]) -> None:
        """Raise when the shared libraries of an existing environment need reinstalling.

        :param verbose: show the output of the installer.
        :param pip_args: extra arguments for the installer.
        :raises PipxError: when the shared libraries are invalid and cannot be upgraded automatically.
        """
        if self._existing and self.uses_shared_libs:
            pip_args = without_requirements(pip_args)
            if SHARED_LIBS.is_valid:
                if shared_libs_auto_upgrade_disabled():
                    _LOGGER.info(
                        "Skipping shared libs auto-upgrade because %s is set.", DISABLE_SHARED_LIBS_AUTO_UPGRADE
                    )
                elif SHARED_LIBS.needs_upgrade:
                    SHARED_LIBS.upgrade(verbose=verbose, pip_args=pip_args)
            else:
                SHARED_LIBS.create(verbose=verbose, pip_args=pip_args)

            if not SHARED_LIBS.is_valid:
                msg: Final[str] = (
                    f"Error: pipx's shared venv {SHARED_LIBS.root} is invalid and needs re-installation. To fix this, "
                    f"install or reinstall a package. For example:\n  pipx install {self.root.name} --force"
                )
                raise PipxError(msg, keep_newlines=True)

    @property
    def uses_shared_libs(self) -> bool:
        """Return whether the environment runs from the shared libraries.

        A new environment asks its backend; an existing one answers from its record, or from its .pth file when the
        record predates the backend field.
        """
        if not self._existing:
            return self.backend.needs_shared_libs()
        if self._uses_shared_libs_cache is not None:
            return self._uses_shared_libs_cache
        # metadata 0.6 and later records the backend; an older or missing record falls back to probing for the .pth file
        recorded_version: Final[str | None] = self.pipx_metadata.read_metadata_version
        if recorded_version is not None and Version(recorded_version) >= _BACKEND_METADATA_VERSION:
            uses_shared = self.pipx_metadata.backend == "pip"
        else:
            uses_shared = next(self.root.glob(f"**/{PIPX_SHARED_PTH}"), None) is not None
        self._uses_shared_libs_cache = uses_shared
        return uses_shared

    @property
    def backend(self) -> Backend:
        """The backend that installs the packages of the environment."""
        return self._backend.backend

    def create_venv(self, venv_args: list[str], pip_args: list[str], *, override_shared: bool = False) -> None:
        """Create the virtual environment on disk with its backend.

        :param venv_args: extra arguments for the venv module or uv.
        :param pip_args: extra arguments for the installer.
        :param override_shared: create the environment with the shared libraries, even when the backend would not.
        """
        _LOGGER.info("Creating virtual environment")
        if override_shared:
            assert_not_pip_under_uv("pip", self._backend.name)
        if (interpreter := Path(self.python)).name != self.python:
            self.python = absolute_python_path(interpreter)
        self.backend.create_venv(
            self.root,
            python=self.python,
            venv_args=venv_args,
            pip_args=pip_args,
            include_pip=override_shared,
            verbose=self.verbose,
        )
        self._site_packages = None

        self.pipx_metadata.venv_args = venv_args
        # recorded only here, so a --backend override on an existing venv (`pipx upgrade --backend uv`) cannot flip it
        self.pipx_metadata.backend = self._backend.name
        # update_package_metadata records it from the package inspection, sparing a `python --version` run
        self.pipx_metadata.python_version = None
        if source_interpreter := which_on_path(self.python):
            self.pipx_metadata.source_interpreter = recordable_interpreter(Path(source_interpreter))

    def remove_venv(self) -> None:
        """Remove the environment when this operation created it, otherwise only warn that it is kept."""
        if self.safe_to_remove():
            rmdir(self.root)
        else:
            _LOGGER.warning(
                pipx_wrap(
                    f"""
                    {HAZARD}  Not removing existing venv {self.root} because it
                    was not created in this session
                    """,
                    subsequent_indent=" " * 4,
                    stream=sys.stderr,
                )
            )

    def safe_to_remove(self) -> bool:
        """Return whether this operation created the environment, which makes it safe to remove.

        :returns: whether it can be removed.
        """
        return not self._existing

    def upgrade_packaging_libraries(self, pip_args: list[str]) -> None:
        """Upgrade the packaging libraries, such as pip, in an environment that ships its own.

        :param pip_args: extra arguments for the installer.
        """
        # check_upgrade_shared_libs owns the shared pip, refreshing it when stale or below its floor unless disabled; a
        # uv venv has nothing to upgrade, and checking before building UvBackend keeps `upgrade-all` working once uv is
        # gone
        if self.uses_shared_libs or self._backend.name == "uv":
            return
        with self.pipx_metadata.preserved():
            self.backend.upgrade_packaging_libraries(self.installer_python, pip_args)

    @property
    def installer_python(self) -> Path:
        """The validated environment interpreter to pass to installers.

        :raises PipxError: when the interpreter or environment cannot be trusted.
        """
        self._validate_python_trust()
        # without pyvenv.cfg the venv's python link starts the base interpreter, and the installer would write there
        if not (self.root / "pyvenv.cfg").is_file():
            msg = (
                f"{self.root} has no pyvenv.cfg, so it is no longer a virtual environment.\n"
                "Running the installer there would change the Python it was created from instead.\n"
                f"To fix, execute: pipx reinstall {self.root.name}"
            )
            raise PipxError(msg, wrap_message=False)
        if self.uses_shared_libs:
            SHARED_LIBS.refresh_pth(self.root, self.site_packages[0])
        return self.python_path

    def _validate_python_trust(self) -> None:
        if self._existing and (self.pipx_metadata.read_metadata_version is not None or self.python_path.is_file()):
            require_trusted_venv_python(self.python_path, self.name)

    @property
    def name(self) -> str:
        """The name of the environment, the main package with its suffix."""
        if (package := self.pipx_metadata.main_package.package) is None:
            return self.root.name
        return f"{package}{self.pipx_metadata.main_package.exposure.suffix}"

    @property
    def site_packages(self) -> list[Path]:
        """The directories of the site-packages of the environment."""
        if self._site_packages is None:
            self._site_packages = get_site_packages(self.maintenance_python)
        return self._site_packages

    @property
    def maintenance_python(self) -> Path:
        """Return the environment's interpreter after checking that another account cannot replace it."""
        self._validate_python_trust()
        return self.python_path

    def uninstall_packages(self, *packages: str, was_injected: bool = False) -> None:
        """Uninstall packages from the environment.

        :param packages: the names of the packages to uninstall.
        :param was_injected: whether the packages were injected, which changes the error message.
        :raises PipxError: when the backend fails to uninstall them.
        """
        for package in packages:
            _LOGGER.info("Uninstalling %s", package)
        names: Final[str] = ", ".join(packages)
        # resolved outside the try, which would replace the reason with a generic "Error uninstalling"
        venv_python: Final[Path] = self.installer_python
        try:
            with animate(f"uninstalling {names}", do_animation=self.do_animation), self.pipx_metadata.preserved():
                self.backend.uninstall(
                    venv_root=self.root,
                    venv_python=venv_python,
                    packages=packages,
                    verbose=self.verbose,
                )
        except PipxError as error:
            _LOGGER.info(error)
            msg = f"Error uninstalling {names}."
            raise PipxError(msg) from None

        if was_injected:
            for package in packages:
                self.pipx_metadata.injected_packages.pop(package)
            self.pipx_metadata.write()

    def install_package(  # ruff:ignore[too-many-arguments]  # flat install API mirroring the CLI's install options
        self,
        package_name: str,
        package_or_url: str,
        pip_args: list[str],
        *,
        exposure: ExposureOptions,
        is_main_package: bool,
        replay_constraints: Path | None = None,
        install_only_pip_args: list[str] | None = None,
        injection: bool = False,
        expected_apps: Sequence[str] | None = None,
        lock_file: Path | None = None,
        pinned: bool | None = None,
        cooldown_days: int | None = None,
        extra_requirements: Sequence[str] = (),
        preinstall_packages: Sequence[str] | None = None,
    ) -> VenvMetadata:
        """Install a package into the environment, and record its metadata.

        :param package_name: the package the installer resolves, by the name it is known by.
        :param package_or_url: the spec or URL to install.
        :param pip_args: extra arguments for the installer.
        :param exposure: the apps and resources to expose.
        :param is_main_package: whether it is the environment's main package.
        :param replay_constraints: transient constraints for the versions pinned in a replay.
        :param install_only_pip_args: extra arguments for this install only.
        :param injection: whether to preserve other managed distributions while replacing the named one.
        :param expected_apps: the apps the package must provide, or None to check nothing.
        :param lock_file: the lock file the package is installed from.
        :param pinned: whether to pin the package, or None to keep its state.
        :param cooldown_days: skip releases uploaded within this many days.
        :param extra_requirements: requirements to install with the package.
        :param preinstall_packages: specs to record as installed before the main package, or None to keep the
            recorded ones.
        :returns: the metadata of the environment after the installation.
        :raises PipxError: when the installation fails or the package does not provide the expected apps.
        :raises IncompatiblePythonError: when the package needs another Python than the environment's.
        :raises InstalledNameMismatchError: when the installed name differs from the one requested.
        """
        from pipx.replay_constraints import (  # ruff:ignore[import-outside-top-level]  # loads the wheel resolver
            add_replay_constraints,
            preserve_injection_sources,
            replay_installer_args,
            replay_source_args,
            replay_target_spec,
        )

        recorded_cooldown_days: Final[int | None] = cooldown_days
        if lock_file is not None:
            cooldown_days = None
        # a script path can also read as a PyPI name (bare.py) or as extras (dir[1]/app.py), so pin it to the file
        if local_script(package_or_url) is not None:
            package_or_url = str(Path(package_or_url).expanduser().absolute())
        # a user can pass a package name that does not match the one in the URL
        package_or_url = fix_package_name(package_or_url, package_name)
        package_or_url, pip_args = parse_specifier_for_install(package_or_url, pip_args)
        bound_args = replay_source_args(self, package_name, pip_args) if lock_file is None else pip_args
        force_target_only: Final[bool] = (
            bool(preinstall_packages) or injection or bound_args is not pip_args
        ) and install_only_pip_args == ["--force-reinstall"]
        install_args: list[str] = [*(() if force_target_only else install_only_pip_args or ()), *bound_args]
        if lock_file is None:
            install_args = self._with_cooldown(install_args, cooldown_days)
            add_replay_constraints(install_args, replay_constraints)
        local_source: Final[Path | None] = (
            Path(source_without_extras(package_or_url))
            if lock_file is None and Path(package_or_url).is_absolute()
            else None
        )
        previous_records: Final[dict[Path, tuple[int, int, int, int]]] = (
            self._local_source_records() if local_source is not None else {}
        )

        with (
            preserve_injection_sources(self, package_name, enabled=injection) as source_constraints,
            replay_installer_args(self, install_args, source=package_or_url) as installer_args,
            installable_script(
                package_name, replay_target_spec(self, package_name, package_or_url), tuple(expected_apps or ())
            ) as install_spec,
        ):
            if lock_file is None:
                add_replay_constraints(installer_args, source_constraints)
                requirements: Final[list[str]] = [
                    install_spec,
                    *(parse_specifier_for_install(spec, pip_args)[0] for spec in extra_requirements),
                ]
                package_descr: Final[str] = full_package_description(package_name, package_or_url)
                if force_target_only:
                    # pip's force flag refreshes dependencies too. Limit it to the requested distribution.
                    self._install_unlocked_package(
                        package_descr, [requirements[0]], ["--no-deps", "--force-reinstall", *installer_args]
                    )
                self._install_unlocked_package(package_descr, requirements, installer_args)
            else:
                self._install_locked_package(package_name, install_spec, lock_file, installer_args)

        if (
            local_source is not None
            and not self.has_package(package_name)
            and (installed := self._name_installed_from(local_source, previous_records)) is not None
        ):
            raise InstalledNameMismatchError(installed)
        cooldown_days = recorded_cooldown_days
        venv_metadata: Final[VenvMetadata] = self.update_package_metadata(
            package_name=package_name,
            package_or_url=package_or_url,
            pip_args=pip_args,
            exposure=exposure,
            is_main_package=is_main_package,
            expected_apps=expected_apps,
            lock_file=lock_file,
            pinned=pinned,
            cooldown_days=cooldown_days,
            preinstall_packages=preinstall_packages,
        )

        if self.package_metadata[package_name].package_version is None:
            msg = (
                f"Unable to install {full_package_description(package_name, package_or_url)}.\n"
                "Check the name or spec for errors, and verify that it can be installed with pip."
            )
            raise PipxError(msg, wrap_message=False)
        return venv_metadata

    def _with_cooldown(self, pip_args: list[str], cooldown_days: int | None) -> list[str]:
        self.validate_pip_cutoff(pip_args, cooldown_days)
        return with_installer_options(pip_args, self.backend.cooldown_args(cooldown_days))

    def validate_pip_cutoff(self, pip_args: list[str], cooldown_days: int | None) -> None:
        """Validate the effective upload cutoff before pip does shared maintenance.

        :param pip_args: the installer arguments to check.
        :param cooldown_days: the requested cooldown.
        :raises PipxError: when pip would combine two cutoffs.
        """
        if self._backend.name == "pip":
            assert_single_pip_cutoff(pip_args, cooldown_days)

    def _local_source_records(self) -> dict[Path, tuple[int, int, int, int]]:
        records: Final[dict[Path, tuple[int, int, int, int]]] = {}
        for directory in self._dist_info_dirs():
            try:
                status = (directory / "direct_url.json").stat(follow_symlinks=False)
            except OSError:
                continue
            if stat.S_ISREG(status.st_mode):
                records[directory] = (status.st_ino, status.st_mtime_ns, status.st_ctime_ns, status.st_size)
        return records

    def _dist_info_dirs(self) -> set[Path]:
        return {path for directory in self.site_packages for path in directory.glob("*.dist-info")}

    def _install_unlocked_package(self, package_descr: str, requirements: list[str], pip_args: list[str]) -> None:
        _LOGGER.info("Installing %s", package_descr)
        with (
            animate(f"installing {package_descr}", do_animation=self.do_animation),
            self.pipx_metadata.preserved(),
        ):
            process = self.backend.install(
                venv_root=self.root,
                venv_python=self.installer_python,
                requirements=requirements,
                pip_args=pip_args,
                log_pip_errors=False,
                verbose=self.verbose,
            )
            if process.returncode:
                # uv ignores upper bounds, which the caller reads from the metadata after installing the package.
                if constraint := rejected_constraint(process.stderr or ""):
                    raise IncompatiblePythonError(constraint)
                subprocess_post_check_handle_pip_error(process, tool_name=self.backend_name, streamed=self.verbose)
                msg = f"Error installing {package_descr}."
                raise PipxError(msg, backend_output=as_displayed(process.stderr or process.stdout or ""))

    @property
    def backend_name(self) -> str:
        """The name of the backend that installs the packages of the environment."""
        return self._backend.name

    def _install_locked_package(
        self, package_name: str, package_or_url: str, lock_file: Path, pip_args: list[str]
    ) -> None:
        _LOGGER.info("Installing packages from %s", lock_file)
        with (
            animate(f"installing packages from {lock_file.name}", do_animation=self.do_animation),
            self.pipx_metadata.preserved(),
        ):
            process = self.backend.install_lock(
                venv_root=self.root,
                venv_python=self.installer_python,
                lock_file=lock_file,
                pip_args=without_editable_pip_args(pip_args),
                verbose=self.verbose,
            )
        if process.returncode:
            msg = f"Error installing packages from {lock_file}."
            raise PipxError(msg)

        if valid_pypi_name(package_or_url) is None:
            package_descr: Final[str] = full_package_description(package_name, package_or_url)
            with animate(f"installing {package_descr}", do_animation=self.do_animation), self.pipx_metadata.preserved():
                process = self.backend.install(
                    venv_root=self.root,
                    venv_python=self.installer_python,
                    requirements=[package_or_url],
                    pip_args=pip_args,
                    no_deps=True,
                    verbose=self.verbose,
                )
            if process.returncode:
                msg = f"Error installing {full_package_description(package_name, package_or_url)}."
                raise PipxError(msg)
        elif (distribution := next(self._distributions(package_name), None)) is None:
            msg = f"Lock file {lock_file} does not contain {package_name}."
            raise PipxError(msg)
        elif not package_spec_satisfied(package_or_url, package_name, distribution.version, package_or_url):
            msg = (
                f"Lock file {lock_file} provides {package_name} {distribution.version}, "
                f"which does not satisfy {redact_url_credentials(package_or_url)}."
            )
            raise PipxError(msg)

        process = self.backend.run_raw_pip(
            venv_root=self.root,
            venv_python=self.installer_python,
            args=["check"],
            verbose=self.verbose,
        )
        if process.returncode:
            error: Final[str] = (process.stdout or process.stderr or "dependency check failed").strip()
            msg = f"Lock file {lock_file} does not satisfy {package_name}: {error}"
            raise PipxError(msg, wrap_message=False)

    def _distributions(self, name: str | None) -> Iterator[Distribution]:
        from importlib.metadata import Distribution  # ruff:ignore[import-outside-top-level]  # slows startup

        return iter(Distribution.discover(name=name, path=[str(path) for path in self.site_packages]))

    def has_package(self, package_name: str) -> bool:
        """Return whether a distribution of the given name is installed in the environment.

        :param package_name: the package whose installation is checked.
        :returns: whether it is installed.
        """
        return next(self._distributions(package_name), None) is not None

    def _name_installed_from(self, source: Path, previous: dict[Path, tuple[int, int, int, int]]) -> str | None:
        # Installed distributions can supply their own source records.
        matches: Final[list[str]] = []
        for directory, identity in self._local_source_records().items():
            if previous.get(directory) == identity:
                continue
            if self._installed_local_source(directory) != source or (name := self._dist_info_name(directory)) is None:
                continue
            try:
                normalized = canonicalize_name(name, validate=True)
            except InvalidName:
                continue
            if normalized == self._distribution_name(directory):
                matches.append(name)
        return matches[0] if len(matches) == 1 else None

    @staticmethod
    def _installed_local_source(directory: Path) -> Path | None:
        from urllib.parse import urlsplit  # ruff:ignore[import-outside-top-level]  # slows startup
        from urllib.request import url2pathname  # ruff:ignore[import-outside-top-level]  # slows startup

        if (source := Venv._installed_source(directory)) is None:
            return None
        try:
            parts = urlsplit(source.url)
            if parts.scheme == "file" and not parts.query and not parts.fragment:
                return Path(url2pathname(f"//{parts.netloc}{parts.path}" if parts.netloc else parts.path))
        except (OSError, ValueError):
            return None
        return None

    @staticmethod
    def _installed_source(directory: Path) -> _InstalledSource | None:
        import json  # ruff:ignore[import-outside-top-level]  # slows startup

        try:
            data: Final[JsonValue] = json.loads((directory / "direct_url.json").read_text(encoding="utf-8"))
        except (OSError, UnicodeDecodeError, json.JSONDecodeError):
            return None
        if not isinstance(data, dict) or not isinstance(url := data.get("url"), str):
            return None
        vcs_info: Final[JsonValue] = data.get("vcs_info")
        revision: Final[JsonValue] = vcs_info.get("requested_revision") if isinstance(vcs_info, dict) else None
        subdirectory: Final[JsonValue] = data.get("subdirectory")
        return _InstalledSource(
            url,
            subdirectory if isinstance(subdirectory, str) else None,
            revision if isinstance(revision, str) else None,
        )

    @staticmethod
    def _dist_info_name(directory: Path) -> str | None:
        try:
            metadata: str = (directory / "METADATA").read_text(encoding="utf-8")
        except (OSError, UnicodeDecodeError):
            return None
        for line in metadata.splitlines():
            if line.lower().startswith("name:"):
                return line.partition(":")[2].strip()
            if not line.strip():
                return None
        return None

    @staticmethod
    def _distribution_name(metadata_dir: Path) -> NormalizedName | None:
        # an interrupted pip leaves `~name-1.0.dist-info` behind, and uv rejects such a name as an `--exclude` value
        try:
            return canonicalize_name(metadata_dir.name.partition("-")[0], validate=True)
        except InvalidName:
            return None

    def update_package_metadata(  # ruff:ignore[too-many-arguments]  # writes the full PackageInfo record from the CLI's install options
        self,
        package_name: str,
        package_or_url: str,
        pip_args: list[str],
        *,
        exposure: ExposureOptions,
        is_main_package: bool,
        pin_versions: Mapping[str, str] | None = None,
        pinned: bool | None = None,
        expected_apps: Sequence[str] | None = None,
        lock_file: Path | None = None,
        cooldown_days: int | None = None,
        preinstall_packages: Sequence[str] | None = None,
    ) -> VenvMetadata:
        """Write the metadata of a package into the environment's pipx metadata file.

        :param package_name: the package whose record is written, by its name.
        :param package_or_url: the spec or URL it was installed from.
        :param pip_args: the pip arguments to record.
        :param exposure: the apps and resources to expose.
        :param is_main_package: whether it is the environment's main package.
        :param pin_versions: pinned dependency versions to validate before saving replayed resources.
        :param pinned: whether to pin it, or None to keep its state.
        :param expected_apps: the apps the package must provide, or None to check nothing.
        :param lock_file: the lock file it was installed from.
        :param cooldown_days: the cooldown it was installed with.
        :param preinstall_packages: specs to record as installed before the main package, or None to keep the
            recorded ones.
        :returns: the metadata of the package.
        :raises PipxError: when a dependency whose resources are requested is not installed.
        """
        venv_package_metadata: Final[VenvMetadata] = self.get_venv_metadata_for_package(
            package_name, get_extras(package_or_url), pin_versions=pin_versions
        )
        if self.pipx_metadata.python_version is None:
            self.pipx_metadata.python_version = venv_package_metadata.python_version
        if expected_apps is None:
            expected_apps = (
                self.package_metadata[package_name].expected_apps if package_name in self.package_metadata else ()
            )
        if lock_file is None:
            lock_file = self.package_metadata[package_name].lock_file if package_name in self.package_metadata else None
        included_dependencies: Final[list[str]] = list(
            dict.fromkeys(canonicalize_name(name) for name in exposure.include_resources_from)
        )
        available_dependencies: Final[set[str]] = (
            venv_package_metadata.resources.app_paths_of_dependencies.keys()
            | venv_package_metadata.resources.man_paths_of_dependencies.keys()
            | venv_package_metadata.resources.completion_paths_of_dependencies.keys()
        )
        if missing_dependencies := sorted(set(included_dependencies) - available_dependencies):
            msg = (
                f"Cannot expose resources from {', '.join(missing_dependencies)} for package {package_name}. "
                "Dependencies with apps, manual pages, or shell completions: "
                f"{', '.join(sorted(available_dependencies)) or 'none'}."
            )
            raise PipxError(msg)
        if cooldown_days is None:
            cooldown_days = (
                self.package_metadata[package_name].cooldown_days if package_name in self.package_metadata else None
            )
        if pinned is None:
            pinned = self.package_metadata[package_name].pinned if package_name in self.package_metadata else False
        package_info: Final[PackageInfo] = PackageInfo(
            package=package_name,
            package_or_url=parse_specifier_for_metadata(package_or_url),
            pip_args=recordable_pip_args(pip_args),
            exposure=replace(exposure, include_resources_from=included_dependencies),
            resources=venv_package_metadata.resources,
            package_version=venv_package_metadata.package_version,
            expected_apps=list(dict.fromkeys(expected_apps)),
            lock_file=lock_file,
            cooldown_days=cooldown_days,
            pinned=pinned,
            preinstall_packages=self._preinstall_packages_to_record(
                package_name, preinstall_packages, is_main_package=is_main_package
            ),
        )
        if is_main_package:
            self.pipx_metadata.main_package = package_info
        else:
            self.pipx_metadata.injected_packages[package_name] = package_info

        self.pipx_metadata.write()
        return venv_package_metadata

    def get_venv_metadata_for_package(
        self, package_name: str, package_extras: set[str], *, pin_versions: Mapping[str, str] | None = None
    ) -> VenvMetadata:
        """Inspect the environment for the apps and resources of a package.

        :param package_name: the package whose recorded metadata is read.
        :param package_extras: the extras the package was installed with.
        :param pin_versions: restored pins whose versions must satisfy dependency requirements.
        :returns: the metadata found.
        """
        from pipx.venv_inspect import inspect_venv  # ruff:ignore[import-outside-top-level]  # pulls in packaging.requirements, slows startup

        self._validate_python_trust()
        data_start: Final[float] = time.time()
        venv_metadata: Final[VenvMetadata] = inspect_venv(
            package_name, package_extras, self.bin_path, self.python_path, self.man_path, pin_versions=pin_versions
        )
        _LOGGER.info("get_venv_metadata_for_package: %.0fms", 1e3 * (time.time() - data_start))
        return venv_metadata

    def _preinstall_packages_to_record(
        self, package_name: str, preinstall_packages: Sequence[str] | None, *, is_main_package: bool
    ) -> list[str] | None:
        # an injected package is not a preinstall step; an upgrade of the main package names no new specs and keeps
        # the ones already on file
        if not is_main_package:
            return []
        if preinstall_packages is None:
            recorded = self.package_metadata.get(package_name)
            return [] if recorded is None else recorded.preinstall_packages
        return list(preinstall_packages)

    @property
    def package_metadata(self) -> dict[str, PackageInfo]:
        """The metadata of every package in the environment, keyed by package name."""
        packages: Final[dict[str, PackageInfo]] = self.pipx_metadata.injected_packages.copy()
        if (main_package := self.pipx_metadata.main_package).package is not None:
            packages[main_package.package] = main_package
        return packages

    def check_upgrade_cutoffs(self, pip_args_by_package: dict[str, list[str]], cooldown_days: int | None) -> None:
        """Validate the cutoffs before an upgrade can rewrite cooldown metadata.

        :param pip_args_by_package: the arguments for each affected package.
        :param cooldown_days: the requested cooldown or None to preserve each package's setting.
        :raises PipxError: when a pip upgrade would combine both cutoff settings.
        """
        if self._backend.name != "pip":
            return
        for name, pip_args in pip_args_by_package.items():
            package: Final[PackageInfo] = self.package_metadata[name]
            if not package.pinned:
                assert_single_pip_cutoff(pip_args, package.cooldown_days if cooldown_days is None else cooldown_days)

    def install_unmanaged_packages(
        self,
        requirements: list[str],
        pip_args: list[str],
        cooldown_days: int | None,
        *,
        package_name: str | None = None,
    ) -> None:
        """Install requirements into the environment, without recording them as a package.

        :param requirements: the requirements to install.
        :param pip_args: extra arguments for the installer.
        :param cooldown_days: skip releases uploaded fewer days ago than this.
        :param package_name: the recorded name when installing a temporary wheel.
        :raises PipxError: when the installation fails.
        """
        from pipx.replay_constraints import replay_installer_args  # ruff:ignore[import-outside-top-level]  # loads the wheel resolver

        _LOGGER.info(
            "Installing %s", package_descr := package_name or ", ".join(map(redact_url_credentials, requirements))
        )
        with (
            animate(f"installing {package_descr}", do_animation=self.do_animation),
            self.pipx_metadata.preserved(),
            replay_installer_args(self, self._with_cooldown(pip_args, cooldown_days)) as installer_args,
        ):
            process: Final[CompletedProcess[str]] = self.backend.install(
                venv_root=self.root,
                venv_python=self.installer_python,
                requirements=list(requirements),
                pip_args=installer_args,
                verbose=self.verbose,
            )
        if process.returncode:
            msg = f"Error installing {package_descr}."
            raise PipxError(msg)

    def install_package_no_deps(
        self,
        package_or_url: str,
        pip_args: list[str],
        cooldown_days: int | None,
    ) -> str:
        """Install a package without its dependencies, and return the name of the installed package.

        :param package_or_url: the package spec or URL to install.
        :param pip_args: extra arguments for the installer.
        :param cooldown_days: skip releases uploaded fewer days ago than this.
        :returns: the normalized name of the installed package.
        :raises PipxError: when the installation fails or the installed package cannot be identified.
        :raises IncompatiblePythonError: when the package needs another Python than the environment's.
        """
        with animate(
            f"determining package name from {redact_url_credentials(package_or_url)!r}", do_animation=self.do_animation
        ):
            old_package_set: Final[set[str]] = self.list_installed_packages()
            old_dist_info_dirs: Final[set[Path]] = self._dist_info_dirs()
            process: Final[CompletedProcess[str]] = self.backend.install(
                venv_root=self.root,
                venv_python=self.installer_python,
                requirements=[package_or_url],
                pip_args=self._with_cooldown(pip_args, cooldown_days),
                no_deps=True,
                log_pip_errors=False,
                verbose=self.verbose,
            )
        if process.returncode:
            error_output: Final[str] = (process.stderr or process.stdout or "").strip()
            if constraint := rejected_constraint(error_output):
                raise IncompatiblePythonError(constraint)
            if error_output and not self.verbose:
                raise PipxError(error_output, wrap_message=False)
            msg = f"""
                Error determining package name from spec {redact_url_credentials(package_or_url)!r}.
                See installer output for details.
                """
            raise PipxError(msg, backend_output=as_displayed(error_output))

        installed_packages: Final[set[str]] = self.list_installed_packages() - old_package_set
        if len(installed_packages) == 1:
            package_name: Final[str] = installed_packages.pop()
            _LOGGER.info("Determined package name: %s", package_name)
        else:
            _LOGGER.info("old_package_set = %s", old_package_set)
            _LOGGER.info("install_packages = %s", installed_packages)
            msg = f"""
                Cannot determine package name from spec {redact_url_credentials(package_or_url)!r}.
                Check package spec for errors.
                """
            raise PipxError(msg)

        # the installer unpacks a wheel's data files after validating its METADATA, so they can rewrite the listed name,
        # but the .dist-info directory keeps the name the installer accepted
        if any(
            self._distribution_name(path) != canonicalize_name(package_name)
            for path in self._dist_info_dirs() - old_dist_info_dirs
        ):
            msg = f"""
                The package installed from spec {redact_url_credentials(package_or_url)!r} declares the name
                {package_name!r}, which is not the name the installer installed it under.
                """
            raise PipxError(msg)

        validate_wheel_source_name(package_or_url, package_name)
        return package_name

    def list_installed_packages(self, *, not_required: bool = False) -> set[str]:
        """Return the names of the packages installed in the environment.

        :param not_required: return only the packages that no other package requires.
        :returns: the normalized names of the packages.
        """
        return self.backend.list_installed(
            venv_root=self.root,
            venv_python=self.installer_python,
            not_required=not_required,
        )

    def list_outdated_packages(self, index_args: list[str], packages: Collection[str]) -> tuple[OutdatedPackage, ...]:
        """Return the installed packages that have a newer version in the index.

        :param index_args: the index arguments to query.
        :param packages: the names of the packages to check.
        :returns: the outdated packages.
        """
        # pip and uv query the index for every installed distribution unless told to exclude it
        return self.backend.list_outdated(
            venv_root=self.root,
            venv_python=self.installer_python,
            index_args=index_args,
            exclude=sorted(self.installed_distribution_names(include_shared=True).difference(packages)),
        )

    def installed_distribution_names(self, *, include_shared: bool) -> set[str]:
        """Return the distributions installed in this environment.

        :param include_shared: include pipx's shared libraries when linked.
        :returns: normalized distribution names.
        """
        # the directory name carries the distribution name, so a broken METADATA file cannot fail the listing
        site_packages: Final[list[Path]] = list(self.site_packages)
        if include_shared and (shared_pth := site_packages[0] / PIPX_SHARED_PTH).is_file():
            site_packages.extend(Path(line) for line in read_pth_file(shared_pth).splitlines())
        names: Final[set[str]] = set()
        for directory in site_packages:
            for pattern in ("*.dist-info", "*.egg-info"):
                names.update(name for path in directory.glob(pattern) if (name := self._distribution_name(path)))
        return names

    def run_app(  # ruff:ignore[too-many-arguments]  # The environment is optional for callers that inherit PATH.
        self,
        app: str,
        filename: str,
        app_args: list[str],
        *,
        python_args: list[str],
        app_inferred: bool = False,
        env: dict[str, str] | None = None,
    ) -> NoReturn:
        """Run an app of the environment, replacing the current process.

        :param app: the name of the app.
        :param filename: the file name of the app in the bin directory.
        :param app_args: the arguments to pass to the app.
        :param python_args: the arguments to pass to the Python interpreter.
        :param app_inferred: whether the app name was inferred from the package rather than given by the user.
        :param env: the environment to pass to the program, or None to inherit it.
        :raises PipxError: when Python arguments are given for an app that is not a Python entry point.
        """
        entry_point = self._find_entry_point(app, "pipx.run", app_inferred=app_inferred)
        if entry_point is None and python_args:
            entry_point = self._find_entry_point(app, "console_scripts")

        if entry_point is None:
            if python_args:
                msg = f"Cannot pass Python arguments because {app!r} is not a Python entry point."
                raise PipxError(msg)
            exec_app([str(self.bin_path / filename), *app_args], env=env)

        _LOGGER.info("Using discovered entry point for 'pipx run'")
        code: Final[str] = (
            "import sys\nfrom importlib.metadata import EntryPoint\n"
            f"sys.argv[0] = {entry_point.name!r}\n"
            f"sys.exit(EntryPoint(name={entry_point.name!r}, value={entry_point.value!r}, "
            f"group={entry_point.group!r}).load()())\n"
        )
        exec_app([str(self.python_path), "-P", *python_args, "-c", code, *app_args], env=env)

    def _find_entry_point(self, app: str, group: str, *, app_inferred: bool = False) -> EntryPoint | None:
        if not self.python_path.exists():
            return None
        fallback: EntryPoint | None = None
        for dist in self._distributions(self.main_package_name):
            for entry_point in dist.entry_points:
                if entry_point.group != group:
                    continue
                if entry_point.name == app:
                    return entry_point
                if (
                    fallback is None
                    and group == "pipx.run"
                    and app_inferred
                    and dist.metadata["Name"] == entry_point.name
                ):
                    fallback = entry_point
        return fallback

    @property
    def main_package_name(self) -> str:
        """The name of the main package of the environment."""
        if (package := self.pipx_metadata.main_package.package) is None:
            # without a record this venv comes from pipx before 0.15, which named it after the main package
            return self.root.name
        return package

    def has_app(self, app: str, filename: str, *, app_inferred: bool = False) -> bool:
        """Return whether the environment provides an app.

        :param app: the name of the app.
        :param filename: the file name of the app in the bin directory.
        :param app_inferred: whether the app name was inferred from the package rather than given by the user.
        :returns: whether the app is provided.
        """
        if self._find_entry_point(app, "pipx.run", app_inferred=app_inferred) is not None:
            return True
        return (self.bin_path / filename).is_file()

    def upgrade_package_no_metadata(self, package_spec: str, pip_args: list[str], cooldown_days: int | None) -> None:
        """Upgrade a package of an environment that has no pipx metadata.

        :param package_spec: the requirement to install before the main package.
        :param pip_args: extra arguments for the installer.
        :param cooldown_days: skip releases uploaded fewer days ago than this.
        """
        from pipx.replay_constraints import (  # ruff:ignore[import-outside-top-level]  # loads the wheel resolver
            replay_installer_args,
            replay_source_args,
        )

        _LOGGER.info("Upgrading %s", package_descr := full_package_description(package_spec, package_spec))
        selector: Final[str | None] = (
            valid_pypi_name(package_spec) or local_project_name(package_spec)
            if self.backend_name == "uv"
            else package_spec
        )
        pip_args = absolute_path_pip_args(pip_args, Path.cwd())
        args = replay_source_args(self, None, self._with_cooldown(pip_args, cooldown_days), transport=pip_args)
        with (
            animate(f"upgrading {package_descr}", do_animation=self.do_animation),
            self.pipx_metadata.preserved(),
            replay_installer_args(self, args) as installer_args,
        ):
            process: Final[CompletedProcess[str]] = self.backend.install(
                venv_root=self.root,
                venv_python=self.installer_python,
                requirements=[package_spec],
                pip_args=installer_args,
                upgrade_package=selector,
                log_pip_errors=False,
                verbose=self.verbose,
            )
        subprocess_post_check(process, streamed=self.verbose)

    def upgrade_package(  # ruff:ignore[too-many-arguments]  # flat upgrade API mirroring the CLI's upgrade options
        self,
        package_name: str,
        package_or_url: str,
        pip_args: list[str],
        *,
        exposure: ExposureOptions,
        is_main_package: bool,
        upgrade_only_pip_args: list[str] | None = None,
        expected_apps: Sequence[str] | None,
        cooldown_days: int | None,
    ) -> None:
        """Upgrade a package of the environment and update its metadata.

        :param package_name: the package whose record is updated, by its name.
        :param package_or_url: the package spec or URL it was installed from.
        :param pip_args: extra arguments for the installer.
        :param exposure: the apps and resources to expose.
        :param is_main_package: whether the package is the one the environment was created for.
        :param upgrade_only_pip_args: extra arguments for the upgrade only, not recorded.
        :param expected_apps: the apps the package must provide, or None to check nothing.
        :param cooldown_days: skip releases uploaded fewer days ago than this.
        """
        _LOGGER.info("Upgrading %s", package_descr := full_package_description(package_name, package_or_url))
        if local_script(package_or_url) is not None:
            package_or_url = str(Path(package_or_url).expanduser().absolute())
        pip_args = absolute_path_pip_args(pip_args, Path.cwd())
        with (
            script_installer_args(
                package_or_url,
                self.root,
                [*(upgrade_only_pip_args or []), *pip_args],
                uv=self._backend.name == UV,
            ) as installer_args,
            installable_script(package_name, package_or_url, tuple(expected_apps or ())) as install_spec,
            animate(f"upgrading {package_descr}", do_animation=self.do_animation),
            self.pipx_metadata.preserved(),
        ):
            process: Final[CompletedProcess[str]] = self.backend.install(
                venv_root=self.root,
                venv_python=self.installer_python,
                requirements=[install_spec],
                pip_args=self._with_cooldown(installer_args, cooldown_days),
                upgrade_package=package_name,
                log_pip_errors=False,
                verbose=self.verbose,
            )
        subprocess_post_check(process, streamed=self.verbose)

        self.update_package_metadata(
            package_name=package_name,
            package_or_url=package_or_url,
            pip_args=pip_args,
            exposure=exposure,
            is_main_package=is_main_package,
            expected_apps=expected_apps,
            cooldown_days=cooldown_days,
        )

    def run_pip_get_exit_code(self, cmd: list[str]) -> ExitCode:
        """Run pip in the environment and return its exit code.

        :param cmd: the arguments to pass to pip.
        :returns: the exit code of pip.
        """
        installer: Final[Path] = self.installer_python
        installs: Final[bool] = cmd[:1] == ["install"]
        packages: Final[dict[str, PackageInfo]] = self.package_metadata if installs else {}
        indexes, working_dir = self._runpip_index_args(cmd[1:]) if installs else ([], None)
        before: Final[dict[Path, tuple[int, int, int]]] = self.distribution_records(packages) if packages else {}
        with self.pipx_metadata.preserved():
            process: Final[CompletedProcess[str]] = self.backend.run_raw_pip(
                venv_root=self.root,
                venv_python=installer,
                args=cmd,
                capture_stdout=False,
                capture_stderr=False,
                verbose=self.verbose,
                # the user wrote these for their working directory, so relative paths must not name venv-root files
                in_working_dir=True,
            )
        if process.returncode:
            _LOGGER.error("%r failed", " ".join(redact_url_credentials(str(arg)) for arg in process.args))
        elif packages:
            self._refresh_runpip_records(cmd[1:], packages, before, indexes, working_dir)
        return ExitCode(process.returncode)

    def _runpip_index_args(self, args: list[str]) -> tuple[list[str], Path | None]:
        from pipx.package_specifier import raw_install_index_args  # ruff:ignore[import-outside-top-level]  # runpip installs only

        indexes, working_dir = raw_install_index_args(args, Path.cwd(), backend=self.backend_name)
        return indexes, working_dir if self.backend_name == UV else None

    def distribution_records(self, names: Collection[str]) -> dict[Path, tuple[int, int, int]]:
        """Return the filesystem identities of the named installed distributions.

        :param names: distribution names to inspect.
        :returns: metadata identity by distribution directory.
        """
        normalized: Final[set[str]] = {canonicalize_name(name) for name in names}
        records: Final[dict[Path, tuple[int, int, int]]] = {}
        for directory in self._dist_info_dirs():
            if self._distribution_name(directory) not in normalized:
                continue
            try:
                status = (directory / "METADATA").stat()
                # Another uv install can change METADATA's ctime by hard-linking it from the same cache.
                directory_ctime = directory.stat().st_ctime_ns
            except OSError:
                continue
            records[directory] = (status.st_ino, status.st_mtime_ns, directory_ctime)
        return records

    def _refresh_runpip_records(
        self,
        args: list[str],
        packages: dict[str, PackageInfo],
        before: dict[Path, tuple[int, int, int]],
        indexes: list[str],
        working_dir: Path | None,
    ) -> None:
        from importlib.metadata import PathDistribution  # ruff:ignore[import-outside-top-level]  # runpip installs only

        from pipx import package_specifier  # ruff:ignore[import-outside-top-level]  # runpip installs only

        # Successful commands such as --dry-run may leave the managed environment unchanged.
        changed: Final[dict[str, Path]] = {
            name: directory
            for directory, status in self.distribution_records(packages).items()
            if before.get(directory) != status and (name := self._distribution_name(directory)) is not None
        }
        if not changed:
            return
        registered: Final[dict[str, str]] = {canonicalize_name(name): name for name in packages}
        updated: Final[dict[str, PackageInfo]] = {}
        for argument, editable in package_specifier.install_specs(args):
            if (
                requirement := self._runpip_requirement(argument, changed, editable=editable, base=working_dir)
            ) is None:
                continue
            name, spec = requirement
            if (directory := changed.get(name)) is None or not (version := PathDistribution(directory).version):
                continue
            recorded: Final[str] = registered[name]
            package: Final[PackageInfo] = packages[recorded]
            current_args: Final[list[str]] = self.refresh_runpip_args(package.pip_args, indexes, editable=editable)
            if recorded == self.main_package_name:
                self.update_package_metadata(
                    recorded,
                    spec,
                    current_args,
                    exposure=package.exposure,
                    is_main_package=True,
                    expected_apps=package.expected_apps,
                    lock_file=package.lock_file,
                )
                continue
            updated[recorded] = replace(
                package,
                package_or_url=spec,
                package_version=version,
                pip_args=current_args,
            )
        if updated:
            self.pipx_metadata.injected_packages.update(updated)
            self.pipx_metadata.write()

    @staticmethod
    def _runpip_requirement(
        argument: str, changed: Mapping[str, Path], *, editable: bool, base: Path | None
    ) -> tuple[str, str] | None:
        from urllib.parse import urlsplit  # ruff:ignore[import-outside-top-level]  # runpip installs only

        from packaging.requirements import InvalidRequirement, Requirement  # ruff:ignore[import-outside-top-level]  # runpip installs only

        from pipx.package_specifier import local_project_name  # ruff:ignore[import-outside-top-level]  # runpip installs only

        try:
            spec: Final[str] = parse_specifier_for_metadata(argument, base=base)
            with suppress(InvalidRequirement):
                return canonicalize_name(local_project_name(spec) or Requirement(spec).name), spec
            source: Final[str] = source_without_extras(spec)
        except (OSError, PipxError):
            return None
        if editable and (url := urlsplit(source)).scheme.startswith(_VCS_PREFIXES):
            # Pip records the local checkout for editable VCS installs.
            egg: Final[str | None] = next(
                (part.removeprefix("egg=") for part in url.fragment.split("&") if part.startswith("egg=")), None
            )
            if egg is not None:
                with suppress(InvalidName):
                    name: Final[str] = canonicalize_name(egg, validate=True)
                    return (name, spec) if name in changed else None
        matches: Final[list[str]] = [
            name for name, directory in changed.items() if Venv._runpip_source_matches(source, directory)
        ]
        return (matches[0], spec) if len(matches) == 1 else None

    @staticmethod
    def _runpip_source_matches(source: str, directory: Path) -> bool:
        from urllib.parse import unquote, urlsplit  # ruff:ignore[import-outside-top-level]  # opaque runpip operands only

        if (local_path := Path(source)).is_absolute():
            return Venv._installed_local_source(directory) == local_path
        if (installed := Venv._installed_source(directory)) is None:
            return False
        try:
            given, recorded = urlsplit(source), urlsplit(installed.url)
        except ValueError:
            return False
        # Installers record the VCS transport without the VCS prefix or revision.
        if given.scheme.startswith(_VCS_PREFIXES):
            subdirectory: Final[str | None] = next(
                (
                    part.removeprefix("subdirectory=")
                    for part in given.fragment.split("&")
                    if part.startswith("subdirectory=")
                ),
                None,
            )
            if subdirectory != installed.subdirectory:
                return False
            repository_path, separator, revision = given.path.rpartition("@")
            if installed.requested_revision is not None and (
                not separator or unquote(revision) != installed.requested_revision
            ):
                return False
            given = given._replace(
                scheme=given.scheme.partition("+")[2], path=repository_path if separator else given.path
            )
            if given.scheme == "file" and unquote(given.path) == recorded.path:
                given = given._replace(path=recorded.path)
        return given._replace(netloc=given.netloc.rsplit("@", 1)[-1], fragment="") == recorded._replace(
            netloc=recorded.netloc.rsplit("@", 1)[-1], fragment=""
        )

    @staticmethod
    def refresh_runpip_args(existing_pip_args: list[str], index_args: list[str], *, editable: bool) -> list[str]:
        """Record the index and editable mode selected by the latest runpip install.

        :param existing_pip_args: the recorded installer arguments of the package.
        :param index_args: the index options from the successful install, if supplied.
        :param editable: whether the latest install was editable.
        :returns: the updated arguments for reinstall and upgrade.
        """
        pip_args = without_editable_pip_args(existing_pip_args)
        if index_args:
            pip_args = replace_index_options(pip_args, index_args)
        return with_editable_pip_args(pip_args) if editable else pip_args


class _ChosenBackend:
    __slots__ = ("_backend", "name", "source")

    def __init__(self, *, name: str, source: str) -> None:
        self.name: Final[str] = name
        self.source: Final[str] = source
        self._backend: Backend | None = None

    @property
    def backend(self) -> Backend:
        # built on first use, as the uv backend locates its binary when built
        if self._backend is None:
            self._backend = get_backend(self.name)
        return self._backend


def require_trusted_venv_python(interpreter: Path, environment: str) -> None:
    """Check ownership and POSIX mode bits before using the interpreter of an installed environment.

    :param interpreter: the environment's interpreter.
    :param environment: the affected environment's name.
    :raises PipxError: when the interpreter cannot be verified or can be changed by another account.
    """
    if WINDOWS:
        return
    if (problem := _interpreter_path_problem(interpreter.absolute())) is not None:
        location, detail = problem
        msg = (
            f"{environment}: cannot trust the Python interpreter at {location}. "
            f"{detail} `pipx reinstall {environment}` with a trusted Python interpreter."
        )
        raise PipxError(msg, wrap_message=False)


def _interpreter_path_problem(interpreter: Path) -> tuple[Path, str] | None:
    from os import geteuid  # ruff:ignore[import-outside-top-level]  # only available on POSIX

    uid: Final[int] = geteuid()
    macos_admin_gid: Final[int | None] = _macos_admin_gid()
    parent, *parts = interpreter.parts
    directory = Path(parent)
    pending: Final[list[str]] = list(reversed(parts))
    link_count = 0
    max_interpreter_links: Final[int] = 40
    while pending:
        part: Final[str] = pending.pop()
        if part == "..":
            directory = directory.parent
            continue
        component: Final[Path] = directory / part
        if (entry := _interpreter_entry(component)) is None:
            return component, "Run"
        status, target = entry
        if status.st_uid not in {0, uid}:
            return component, f"It belongs to user ID {status.st_uid}. Run"
        if target is not None:
            link_count += 1
            if link_count > max_interpreter_links:
                return component, "Run"
            directory = Path(target.anchor)
            pending.extend(reversed(target.parts[1:]))
            continue
        if (
            detail := _interpreter_component_problem(
                component, status, parent=bool(pending), admin_gid=macos_admin_gid, uid=uid
            )
        ) is not None:
            return component, detail
        if not pending:
            return None
        directory = component
    return directory, "Run"


def _macos_admin_gid() -> int | None:
    if not MACOS:
        return None
    from grp import getgrnam  # ruff:ignore[import-outside-top-level]  # only available on POSIX

    try:
        return getgrnam("admin").gr_gid
    except KeyError:
        return None


def _interpreter_entry(path: Path) -> tuple[stat_result, Path | None] | None:
    try:
        status = path.lstat()
        target = path.parent / path.readlink() if stat.S_ISLNK(status.st_mode) else None
    except OSError:
        return None
    return status, target


def _interpreter_component_problem(
    component: Path, status: stat_result, *, parent: bool, admin_gid: int | None, uid: int
) -> str | None:
    mode: Final[int] = status.st_mode
    # By default macOS administrators can use sudo, and Homebrew uses their group.
    group_write: Final[bool] = bool(
        mode & stat.S_IWGRP and status.st_gid != admin_gid and not private_group(component, status.st_gid)
    )
    # A sticky parent protects the next component, whose ownership must still be checked.
    other_write: Final[bool] = bool(mode & stat.S_IWOTH)
    if (other_write or group_write) and not (parent and mode & stat.S_ISVTX):
        bits = []
        changes = []
        if group_write:
            bits.append(f"g+w (group ID {status.st_gid})")
            changes.append("g-w")
        if other_write:
            bits.append("o+w (others)")
            changes.append("o-w")
        reason = f"The mode includes {' and '.join(bits)}."
        if status.st_uid == uid:
            return f"{reason} Remove it with `chmod {','.join(changes)} {shlex.quote(str(component))}`, or run"
        return f"{reason} Run"
    if stat.S_ISDIR(mode) if parent else stat.S_ISREG(mode):
        return None
    return "Run"


class _InstalledSource(NamedTuple):
    url: str
    subdirectory: str | None
    requested_revision: str | None


__all__ = [
    "RESTORE_STAGE_PREFIX",
    "Venv",
    "VenvContainer",
    "require_trusted_venv_python",
    "reset_backend_override_warnings",
]
