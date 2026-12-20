from __future__ import annotations  # simplint: ignore[catch-all-module]  # established public import path

from pipx.colors import BOLD, RED
from pipx.constants import MACOS, MAN_SECTIONS, WINDOWS
from pipx.emojis import HAZARD, STARS

__lazy_modules__ = [
    "collections",
    "importlib.machinery",
    "packaging.utils",
    "pathlib",
    "pipx.backends",
    "pipx.backends.registry",
    "pipx.fanout",
    "pipx.options",
    "pipx.package_specifier",
    "pipx.paths",
    "pipx.pipx_metadata_file",
    "pipx.resource_copies",
    "pipx.result",
    "pipx.trash",
    "pipx.util",
    "pipx.venv",
    "pipx.wrap",
    "shlex",
    "shutil",
    "tempfile",
    "userpath",
]

import logging
import os
import re
import shlex
import shutil
import sys
import tempfile
import time
from collections import Counter
from contextlib import AbstractContextManager, contextmanager, suppress
from contextvars import ContextVar
from dataclasses import dataclass, fields, replace
from importlib.machinery import all_suffixes
from pathlib import Path
from shutil import which
from tempfile import TemporaryDirectory
from typing import TYPE_CHECKING, Final, Literal, NamedTuple

import userpath
from packaging.utils import canonicalize_name

from pipx.backends import PIP
from pipx.backends.registry import env_default_backend, resolve_backend_name
from pipx.fanout import in_turn
from pipx.options import ExposureOptions
from pipx.package_specifier import (
    changeable_by_others,
    local_project_name,
    parse_specifier_for_install,
    valid_pypi_name,
)
from pipx.paths import CTX
from pipx.pipx_metadata_file import PIPX_INFO_FILENAME, PackageInfo, PipxMetadata
from pipx.resource_copies import copy_source, publish_copy
from pipx.result import OutputMessage, OutputStream
from pipx.trash import safe_unlink
from pipx.util import PipxError, is_file_name, mkdir
from pipx.venv import Venv
from pipx.wrap import escape_control_chars, pipx_wrap, unwrapped

if TYPE_CHECKING:
    from collections.abc import Callable, Collection, Generator, Iterable, Mapping, Sequence
    from contextvars import Token

    from pipx.options import BackendOptions
    from pipx.venv_inspect import VenvMetadata

    _QueuedPublication = tuple[str | None, Callable[[], tuple[OutputMessage, ...]]]

_LOGGER: Final[logging.Logger] = logging.getLogger(__name__)
_SAFE_SUFFIX: Final[re.Pattern[str]] = re.compile(r"[A-Za-z0-9._@+-]*")
# Cache cross-version module names for repeated exposure checks.
_SHADOWED_MODULE_NAMES: Final[frozenset[str]] = sys.stdlib_module_names.union(
    {"pipx"},
    # Names not present in every CPython 3.11 through 3.15 Python/stdlib_module_names.h.
    [
        "_android_support",
        "_apple_support",
        "_ast_unparse",
        "_bootsubprocess",
        "_colorize",
        "_compression",
        "_crypt",
        "_hmac",
        "_interpchannels",
        "_interpqueues",
        "_interpreters",
        "_ios_support",
        "_math_integer",
        "_msi",
        "_opcode_metadata",
        "_py_warnings",
        "_pydatetime",
        "_pylong",
        "_pyrepl",
        "_remote_debugging",
        "_sha2",
        "_sha256",
        "_sha512",
        "_suggestions",
        "_sysconfig",
        "_types",
        "_wmi",
        "_zstd",
        "aifc",
        "annotationlib",
        "asynchat",
        "asyncore",
        "audioop",
        "cgi",
        "cgitb",
        "chunk",
        "compression",
        "crypt",
        "distutils",
        "imghdr",
        "imp",
        "lib2to3",
        "mailcap",
        "msilib",
        "nis",
        "nntplib",
        "ossaudiodev",
        "pipes",
        "profiling",
        "smtpd",
        "sndhdr",
        "spwd",
        "sre_compile",
        "sre_constants",
        "sre_parse",
        "sunau",
        "telnetlib",
        "uu",
        "xdrlib",
    ],
)
# Reuse the compiled suffix matcher across exposure checks.
_CPYTHON_EXTENSION_SUFFIX: Final[re.Pattern[str]] = re.compile(
    r"""
    (?:
        \.(?:cpython-31[1-5]t?d?|abi3t?)(?:-[\w-]+)?\.so  # POSIX versioned or stable ABI
        | (?:_d)?\.cp31[1-5]t?(?:-(?:win\w*|mingw_\w+))?\.pyd  # Windows versioned ABI
        | _d\.pyd                                                      # Windows untagged debug build
    )\Z
    """,
    re.VERBOSE,
)
_SHARED_RESOURCES: Final[ContextVar[frozenset[Path]]] = ContextVar("shared_resources", default=frozenset())
# shared links a fan-out task took over because they dangled, with the target they had and the one written
# None is a user's --force, which replaces whatever holds a name
_REPLACEABLE_RESOURCES: Final[ContextVar[frozenset[Path] | None]] = ContextVar("replaceable_resources", default=None)
_REPLACEABLE_DANGLING: Final[ContextVar[frozenset[Path] | None]] = ContextVar("replaceable_dangling", default=None)
_RESOURCE_DIR_SCANS: Final[ContextVar[dict[Path, _ResourceDirScan] | None]] = ContextVar(
    "resource_dir_scans", default=None
)
_POST_INSTALL_ACTIONS: Final[ContextVar[list[_QueuedPublication] | None]] = ContextVar(
    "post_install_actions", default=None
)
_CAN_SYMLINK_CACHE: Final[dict[Path, bool]] = {}


@contextmanager
def defer_post_install_actions(
    *, enabled: bool, before_publish: Callable[[list[str]], None] | None = None
) -> Generator[list[OutputMessage] | None]:
    """Publish installed resources only after the enclosing rebuild succeeds.

    :param enabled: whether the rebuild must validate before exposing resources.
    :param before_publish: commit the queued package names to a recovery journal before publication.
    :yields: the messages to append when publication finishes, or None when disabled.
    """
    if not enabled or _POST_INSTALL_ACTIONS.get() is not None:
        yield None
        return
    actions: Final[list[_QueuedPublication]] = []
    messages: Final[list[OutputMessage]] = []
    token = _POST_INSTALL_ACTIONS.set(actions)
    try:
        yield messages
    finally:
        _POST_INSTALL_ACTIONS.reset(token)
    if before_publish is not None:
        before_publish([name for name, _ in actions if name is not None])
    for _, action in actions:
        messages.extend(action())


@contextmanager
def expose_shared_resources_in_order(
    venvs_metadata: Iterable[PipxMetadata], local_bin_dir: Path, local_man_dir: Path
) -> Generator[None]:
    """Expose the resources that several environments share in task order.

    :param venvs_metadata: the metadata of the environments in the fan-out.
    :param local_bin_dir: the directory the apps are exposed in.
    :param local_man_dir: the directory the man pages are exposed in.
    :yields: nothing, while the enclosed block runs.
    """
    # a path several environments of a fan-out expose must end up where a one-at-a-time run leaves it, so they expose
    # it in task order; only shared paths wait, as a task waiting for its turn holds one of the fan-out's workers
    counts: Final[Counter[Path]] = Counter()
    for metadata in venvs_metadata:
        counts.update(shareable_paths(metadata, local_bin_dir, local_man_dir))
    token: Final[Token[frozenset[Path]]] = _SHARED_RESOURCES.set(
        frozenset(path for path, count in counts.items() if count > 1)
    )
    try:
        yield
    finally:
        _SHARED_RESOURCES.reset(token)


def shareable_paths(metadata: PipxMetadata, local_bin_dir: Path, local_man_dir: Path) -> set[Path]:
    """Return destinations an environment can share with another install.

    :param metadata: the environment's installation record.
    :param local_bin_dir: the directory for apps.
    :param local_man_dir: the directory for manual pages.
    :returns: the expected destinations, or an empty set for an unreadable record.
    """
    try:
        return _expected_resource_paths(
            metadata, (metadata.main_package, *metadata.injected_packages.values()), local_bin_dir, local_man_dir
        )
    except (AttributeError, TypeError):
        # corrupt metadata, such as a null path list, is for the task of its own environment to report
        return set()


def _expected_resource_paths(
    metadata: PipxMetadata, packages: Collection[PackageInfo], local_bin_dir: Path, local_man_dir: Path
) -> set[Path]:
    if not metadata.exposure_enabled:
        return set()
    return (
        {
            local_bin_dir / add_suffix(path.name, package.exposure.suffix)
            for package in packages
            for path in package.app_paths_to_expose
        }
        | {local_man_dir / path.parent.name / path.name for package in packages for path in package.man_paths_to_expose}
        | {
            CTX.completion_dir / path.parent.parent.name / path.parent.name / path.name
            for package in packages
            for path in package.completion_paths_to_expose
        }
    )


def add_suffix(name: str, suffix: str) -> str:
    """Insert a suffix into an exposed file name.

    Windows opens a file by its extension, so the suffix goes before it there, and at the end elsewhere.

    :param name: the file name to suffix.
    :param suffix: the suffix to insert.
    :returns: the suffixed file name.
    """
    # Windows opens a file by its extension, so hello.py becomes hello@1.py there; the 14 of pip3.14 is a version, not
    # an extension, and POSIX ignores extensions, so elsewhere the suffix goes last
    app: Final[Path] = Path(name)
    if WINDOWS and app.suffix and not app.suffix[1:].isdigit():
        return f"{app.stem}{suffix}{app.suffix}"
    return f"{name}{suffix}"


def is_venv_resource_path(path: Path, directory: Path, venv_root: Path) -> bool:
    """Check whether a recorded entry's parent lies in the current environment's resource directory.

    :param path: the recorded resource path.
    :param directory: the expected resource directory.
    :param venv_root: the current environment root.
    :returns: whether the resolved parent lies in the resource directory within the environment.
    """
    if not path.is_absolute() or not is_file_name(path.name):
        return False
    try:
        directory = directory.resolve()
        # Keep cache-linked files from uv usable by resolving only the entry's parent.
        return directory.is_relative_to(venv_root.resolve()) and path.parent.resolve().is_relative_to(directory)
    except (OSError, RuntimeError, ValueError):
        return False


@contextmanager
def reuse_resource_dir_scans() -> Generator[None]:
    """Reuse directory scans within the enclosed block.

    :yields: nothing, while the enclosed block runs.
    """
    # list and uninstall-all ask every venv which exposed resources it owns, so scanning each shared directory once per
    # command instead of once per venv keeps them linear in the number of venvs
    token: Final[Token[dict[Path, _ResourceDirScan] | None]] = _RESOURCE_DIR_SCANS.set({})
    try:
        yield
    finally:
        _RESOURCE_DIR_SCANS.reset(token)


def package_name_from_spec(  # ruff:ignore[too-many-arguments]  # resolver inputs are independent scalars, not a cohesive struct
    package_spec: str,
    python: str,
    *,
    pip_args: list[str],
    verbose: bool,
    backend: BackendOptions,
    cooldown_days: int | None = None,
) -> str:
    """Return the distribution name of a package spec.

    A PyPI name is used as is; a local project or a URL is installed into a temporary environment to read its name.

    :param package_spec: the package spec, a name, a local project path or a URL.
    :param python: the interpreter for the temporary environment.
    :param pip_args: extra arguments for the installer.
    :param verbose: show the installer output.
    :param backend: the backend options.
    :param cooldown_days: skip releases uploaded fewer days ago than this.
    :returns: the distribution name.
    """
    start_time: Final[float] = time.time()

    if (pypi_name := valid_pypi_name(package_spec)) is not None:
        # pipx keeps the PyPI name even when the installed distribution calls itself something else
        _LOGGER.info("Determined package name: %s", pypi_name)
        _LOGGER.info("Package name determined in %.1fs", time.time() - start_time)
        return pypi_name

    package_spec, pip_args = parse_specifier_for_install(package_spec, pip_args)

    if (project_name := local_project_name(package_spec)) is not None:
        backend_name, _ = resolve_backend_name(
            cli_value=backend.cli, env_value=env_default_backend() if backend.env is None else backend.env
        )
        # match what the installer would report: pip lists the declared name, uv the normalized one
        package_name = project_name if backend_name == PIP else canonicalize_name(project_name)
        _LOGGER.info("Determined package name: %s", package_name)
        _LOGGER.info("Package name determined in %.1fs", time.time() - start_time)
        return package_name

    with tempfile.TemporaryDirectory() as temp_venv_dir:
        venv = Venv(Path(temp_venv_dir), python=python, verbose=verbose, backend=backend)
        # under pip this can be the call that builds the shared libraries, so their pip must come from the user's index
        venv.validate_pip_cutoff(pip_args, cooldown_days)
        venv.create_venv(venv_args=[], pip_args=pip_args)
        package_name = venv.install_package_no_deps(
            package_or_url=package_spec,
            pip_args=pip_args,
            cooldown_days=cooldown_days,
        )

    _LOGGER.info("Package name determined in %.1fs", time.time() - start_time)
    return package_name


def run_post_install_actions(  # ruff:ignore[too-many-arguments]  # post-install needs venv, both resource dirs, and the venv dir
    venv: Venv,
    package_name: str,
    local_bin_dir: Path,
    local_man_dir: Path,
    venv_dir: Path,
    *,
    force: bool,
    previous_resource_paths: set[Path],
) -> tuple[OutputMessage, ...]:
    """Expose a freshly installed package and build the messages that describe it.

    :param venv: the environment of the package.
    :param package_name: the name of the package in the environment.
    :param local_bin_dir: the directory the apps are exposed in.
    :param local_man_dir: the directory the man pages are exposed in.
    :param venv_dir: the directory of the environment.
    :param force: replace resources that already exist.
    :param previous_resource_paths: the resource paths exposed before the install.
    :returns: the messages to print, empty when the logging level hides them.
    :raises PipxError: when the package and its dependencies provide no apps.
    """
    # package_name is the metadata key, so it stays the bare name; the record's suffix field renders the suffix in the
    # summary below
    package_metadata: Final[PackageInfo] = venv.package_metadata[package_name]
    display_name: Final[str] = f"{package_name}{package_metadata.exposure.suffix}"

    if not package_metadata.resources.apps:
        library_name: Final[str] = package_metadata.package or package_name
        library_guidance: Final[str] = (
            "`pipx install` requires an application entry point. "
            f"Add this package to an existing environment with `pipx inject <environment> {library_name}`. "
            f"For a new application environment, place `--preinstall {library_name}` before the application spec."
        )
        if not package_metadata.resources.apps_of_dependencies:
            if venv.safe_to_remove():
                venv.remove_venv()
            msg = f"""
                No apps associated with package {display_name} or its
                dependencies. {library_guidance}
                """
            raise PipxError(msg)
        if not package_metadata.included_dependency_apps:
            if venv.safe_to_remove():
                venv.remove_venv()
            dependency_apps: Final[str] = "\n".join(
                f"{dependency}: {', '.join(app.name for app in apps)}"
                for dependency, apps in package_metadata.resources.app_paths_of_dependencies.items()
            )
            msg = f"""
                No apps associated with package {display_name}. Use
                '--include-resources-from PACKAGE' to select one of the dependencies
                listed below, or '--include-deps' to include all of them.
                {dependency_apps}
                {library_guidance}
                """
            raise PipxError(msg)

    actions: Final[list[_QueuedPublication] | None] = _POST_INSTALL_ACTIONS.get()
    replaceable: Final[frozenset[Path] | None] = _REPLACEABLE_RESOURCES.get()
    dangling: Final[frozenset[Path] | None] = _REPLACEABLE_DANGLING.get()

    def publish() -> tuple[OutputMessage, ...]:
        if actions is not None:
            venv.pipx_metadata.read()
        if venv.pipx_metadata.exposure_enabled:
            if replaceable is None:
                expose_package_resources(venv.package_metadata[package_name], local_bin_dir, local_man_dir, force=force)
            else:
                with force_replaces_only(replaceable, replace_dangling=dangling):
                    expose_package_resources(
                        venv.package_metadata[package_name], local_bin_dir, local_man_dir, force=force
                    )
        remove_stale_venv_resources(previous_resource_paths, venv, local_bin_dir, local_man_dir)

        package_summary, _ = get_venv_summary(venv_dir, package_name=package_name, new_install=True)
        pipx_logger: Final[logging.Logger] = logging.getLogger("pipx")
        if pipx_logger.handlers and pipx_logger.handlers[0].level > logging.WARNING:
            return ()
        messages: Final[list[OutputMessage]] = [OutputMessage(text=package_summary)]
        if not userpath.in_current_path(str(local_bin_dir)):
            messages.append(
                OutputMessage(
                    text=unwrapped(
                        f"""
                        {HAZARD}  Note: '{local_bin_dir}' is not on your PATH
                        environment variable. These apps will not be globally
                        accessible until your PATH is updated. Run `pipx ensurepath` to
                        automatically add it, or manually modify your PATH in your
                        shell's config file (e.g. ~/.bashrc).
                        """
                    ),
                    stream=OutputStream.LOG,
                    wrap_indent=" " * 4,
                )
            )
        messages.append(OutputMessage(text=f"done! {STARS}", stream=OutputStream.STDERR))
        return tuple(messages)

    if actions is not None:
        actions.append((package_name, publish))
        return ()
    return publish()


def expose_package_resources(
    package_metadata: PackageInfo,
    local_bin_dir: Path,
    local_man_dir: Path,
    *,
    force: bool,
) -> list[Path]:
    """Expose the apps, man pages and completions of a package.

    :param package_metadata: the recorded metadata of the installed package, with its apps and man pages.
    :param local_bin_dir: the directory the apps are exposed in.
    :param local_man_dir: the directory the man pages are exposed in.
    :param force: replace resources that already exist.
    :returns: the paths pipx left in place because another file holds them.
    """
    if _defer_resource_action(
        lambda: expose_package_resources(package_metadata, local_bin_dir, local_man_dir, force=force),
        package_name=package_metadata.package,
    ):
        return []
    collisions: Final[list[Path]] = []
    if app_paths := package_metadata.app_paths_to_expose:
        collisions.extend(
            expose_resources_globally(
                "app", local_bin_dir, app_paths, force=force, suffix=package_metadata.exposure.suffix
            )
        )
    if man_paths := package_metadata.man_paths_to_expose:
        collisions.extend(expose_resources_globally("man", local_man_dir, man_paths, force=force))
    if completion_paths := package_metadata.completion_paths_to_expose:
        # the script names the command it completes, so a suffix here would point the shell at a command that is gone
        collisions.extend(expose_resources_globally("completion", CTX.completion_dir, completion_paths, force=force))
    return collisions


def _defer_resource_action(action: Callable[[], object], *, package_name: str | None = None) -> bool:
    if (actions := _POST_INSTALL_ACTIONS.get()) is None:
        return False

    def publish() -> tuple[OutputMessage, ...]:
        action()
        return ()

    actions.append((package_name, publish))
    return True


def expose_resources_globally(
    resource_type: str,
    local_resource_dir: Path,
    resource_paths: list[Path],
    *,
    force: bool,
    suffix: str = "",
) -> list[Path]:
    """Expose resources of one type in their local directory.

    :param resource_type: the kind of resource, ``app``, ``man`` or ``completion``.
    :param local_resource_dir: the directory the resources are exposed in.
    :param resource_paths: the paths of the resources in the environment.
    :param force: replace resources that already exist.
    :param suffix: the suffix to add to each exposed name.
    :returns: the paths pipx left in place because another file holds them.
    :raises PipxError: when a resource name is not a file name.
    """
    collisions: Final[list[Path]] = []
    refused: Final[set[Path]] = set()
    for path in resource_paths:
        # names come from package metadata and pipx_metadata.json; ".." or a path would escape the exposure directory
        if not is_file_name(name := add_suffix(path.name, suffix)):
            msg = (
                f"Refusing to expose {escape_control_chars(str(path))} as {name!r}, which is not a printable file name."
            )
            raise PipxError(msg)
        if resource_type == "app":
            if _skip_refused_app(local_resource_dir / name, path):
                refused.add(path.parent.resolve() / path.name)
                continue
            _add_ignore_environment_to_python_shebang(path)
        src = path.resolve()
        dest_dir = _resource_destination_dir(resource_type, local_resource_dir, src)
        if not dest_dir.is_dir():
            mkdir(dest_dir)
        symlinks: Final[bool] = can_symlink(dest_dir)
        destination: Final[Path] = dest_dir / (name if symlinks else add_suffix(src.name, suffix))
        if resource_type == "app" and _skip_refused_copy(
            path, dest_dir / add_suffix(src.name, suffix), name, symlinks=symlinks
        ):
            continue
        with _in_turn_if_shared(dest_dir / name):
            if (
                collision := _symlink_package_resource(
                    dest_dir,
                    path,
                    force=force,
                    suffix=suffix,
                    executable=(resource_type == "app"),
                )
                if symlinks
                else _copy_package_resource(path, src, destination, force=force)
            ) is None:
                _remove_resource_named_before_last_dot(dest_dir, path, suffix)
            else:
                collisions.append(collision)
    _remove_refused_copies(local_resource_dir, refused)
    return collisions


def _skip_refused_app(destination: Path, source: Path) -> bool:
    if not _refuses_app_name(destination.name, source, destination.parent):
        return False
    if _can_remove_resource(destination):
        with suppress(FileNotFoundError):
            if destination.is_symlink():
                # Compare the first hop without following a link supplied by another environment.
                owner = destination.parent / _without_extended_prefix(str(destination.readlink()))
            else:
                owner = copy_source(destination)
            if owner is not None and str(owner) in {str(source), str(source.parent.resolve() / source.name)}:
                safe_unlink(destination)
    return True


def _refuses_app_name(name: str, path: Path, local_bin_dir: Path) -> bool:
    # Win32 trims the final component. Fold case for case-relaxed Windows import lookups.
    candidate: Final[str] = name.rstrip(". ").lower() if WINDOWS else name
    if (folded := candidate.casefold()).endswith("._pth") or folded in {"pyvenv.cfg", "pybuilddir.txt", "lib"}:
        _LOGGER.warning(
            "%s  Not exposing %s: Python can use this name in %s to locate its configuration or standard library.",
            HAZARD,
            name,
            local_bin_dir,
        )
        return True
    # Launchers can import modules from their own directory before pipx removes it from the import path.
    if path.is_dir():
        modules = [candidate]
    else:
        modules = [candidate.removesuffix(suffix) for suffix in all_suffixes() if candidate.endswith(suffix)]
        if extension := _CPYTHON_EXTENSION_SUFFIX.search(candidate):
            modules.append(candidate[: extension.start()])
    if (
        module := next(
            (
                module
                for module in modules
                if module in _SHADOWED_MODULE_NAMES or (module.startswith("_sysconfigdata_") and "." not in module)
            ),
            None,
        )
    ) is None:
        return False
    _LOGGER.warning(
        "%s  Not exposing %s: a Python script started from %s, such as pip's pipx launcher, would import "
        "it in place of the %s module.",
        HAZARD,
        name,
        local_bin_dir,
        module,
    )
    return True


def _can_remove_resource(path: Path) -> bool:
    if WINDOWS:
        return True
    # Unlink acts on the directory entry. Other accounts must not own it or be able to replace it after this check.
    try:
        return path.lstat().st_uid == os.geteuid() and changeable_by_others(path, follow_leaf_symlink=False) is None
    except FileNotFoundError:
        return False


def _without_extended_prefix(target: str) -> str:
    # Windows reads a link target back as \\?\C:\... or \\?\UNC\server\share\..., a spelling resolve() keeps while the
    # venv paths compared against never use it
    if not WINDOWS:
        return target
    if target.startswith(unc := "\\\\?\\UNC\\"):
        return target.replace(unc, "\\\\", 1)
    return target.removeprefix("\\\\?\\")


def _add_ignore_environment_to_python_shebang(path: Path) -> None:
    if WINDOWS or not path.is_file():
        return

    try:
        first_line, separator, rest = path.read_bytes().partition(b"\n")
    except OSError:
        return
    if not first_line.startswith(b"#!"):
        return

    flag: Final[bytes] = b" -E"
    interpreter: Final[bytes] = first_line[2:]
    if interpreter.endswith(flag):
        return
    if b"python" not in interpreter.lower() or b" " in interpreter or b"\t" in interpreter:
        return
    # macOS refuses a shebang line longer than 512 bytes (newline included) and Linux before 5.1 truncates it at 127,
    # which can cut ` -E` to ` -` and make python run stdin; distlib caps the shebangs it writes at the same bounds
    if len(first_line) + len(separator) + len(flag) > (512 if MACOS else 127):
        return

    # uv hard-links or symlinks installed files to its cache, which other environments share, so write a new inode
    with TemporaryDirectory(dir=path.parent) as directory:
        (rewritten := Path(directory) / path.name).write_bytes(first_line + flag + separator + rest)
        shutil.copymode(path, rewritten)
        rewritten.replace(path)


def _resource_destination_dir(resource_type: str, local_resource_dir: Path, src: Path) -> Path:
    if resource_type == "man":
        return local_resource_dir / src.parent.name
    if resource_type == "completion":
        # a completion section is two levels deep, such as bash-completion/completions
        return local_resource_dir / src.parent.parent.name / src.parent.name
    return local_resource_dir


def can_symlink(local_resource_dir: Path) -> bool:
    """Tell whether a symlink can be created in a directory.

    :param local_resource_dir: the directory the symlink would be created in.
    :returns: whether the directory can hold a symlink.
    """
    if not WINDOWS:
        # even on Unix this depends on the filesystem
        return True

    if local_resource_dir not in _CAN_SYMLINK_CACHE:
        with TemporaryDirectory(dir=local_resource_dir) as directory:
            (target := Path(directory) / "a").touch()
            try:
                (Path(directory) / "b").symlink_to(target)
                _CAN_SYMLINK_CACHE[local_resource_dir] = True
            except (OSError, NotImplementedError):
                _CAN_SYMLINK_CACHE[local_resource_dir] = False

    return _CAN_SYMLINK_CACHE[local_resource_dir]


def _skip_refused_copy(source: Path, destination: Path, link_name: str, *, symlinks: bool) -> bool:
    if destination.name == link_name or (symlinks and copy_source(destination) is None):
        return False
    # A previous copy can use the resolved filename even after this directory gains symlink support.
    return _skip_refused_app(destination, source) and not symlinks


def _in_turn_if_shared(path: Path) -> AbstractContextManager[None]:
    return in_turn(lambda: path not in _SHARED_RESOURCES.get())


def _symlink_package_resource(
    dest_dir: Path,
    path: Path,
    *,
    force: bool,
    suffix: str,
    executable: bool,
) -> Path | None:
    name_suffixed: Final[str] = add_suffix(path.name, suffix)
    symlink_path: Final[Path] = dest_dir / name_suffixed

    if not symlink_path.parent.is_dir():
        mkdir(symlink_path.parent)

    exists: Final[bool] = symlink_path.exists()
    is_symlink: Final[bool] = symlink_path.is_symlink()
    replacing: Final[bool] = (
        force and can_replace_exposed_resource(symlink_path) and (is_symlink or not symlink_path.is_dir())
    )
    if not replacing and (exists or (is_symlink and _keep_dangling_link(symlink_path, path))):
        if exists and _summary_source_matches(symlink_path, path):
            _LOGGER.info("Same path %s and %s", symlink_path, path)
            return None
        _warn_kept_link(symlink_path, path, exists=exists)
        return symlink_path
    existing_executable_on_path: Final[str | None] = which(name_suffixed) if executable else None
    if not _link(symlink_path, path, occupied=exists or is_symlink):
        return _symlink_package_resource(dest_dir, path, force=force, suffix=suffix, executable=executable)

    if existing_executable_on_path and Path(existing_executable_on_path).absolute() != symlink_path.absolute():
        _LOGGER.warning(
            pipx_wrap(
                f"""
                {HAZARD}  Note: {name_suffixed} was already on your
                PATH at {existing_executable_on_path}
                """,
                subsequent_indent=" " * 4,
                stream=sys.stderr,
            )
        )
    return None


def can_replace_exposed_resource(path: Path) -> bool:
    """Check whether the current force scope allows replacing an exposed file.

    :param path: the exposed file.
    :returns: whether a forced exposure may replace it.
    """
    return (replaceable := _REPLACEABLE_RESOURCES.get()) is None or path in replaceable


def _keep_dangling_link(symlink_path: Path, path: Path) -> bool:
    replaceable: Final[frozenset[Path] | None] = _REPLACEABLE_DANGLING.get()
    return (replaceable is not None and symlink_path not in replaceable) or _links_into_another_venv(symlink_path, path)


def _links_into_another_venv(symlink_path: Path, path: Path) -> bool:
    with suppress(FileNotFoundError):
        if not WINDOWS and symlink_path.lstat().st_uid != os.geteuid():
            return True
    # an installer removes a package's old files before it writes the new ones, and another task of a fan-out or another
    # pipx run can expose meanwhile, so a dangling link into a venv that still exists is that venv's, not a left-over
    venvs: Final[Path] = CTX.venvs.resolve()
    try:
        target: Final[Path] = symlink_path.resolve()
    except RuntimeError:  # a symlink loop, which Python before 3.13 reports this way
        return False
    venv_dir: Final[Path | None] = next((parent for parent in target.parents if parent.parent == venvs), None)
    if venv_dir is None or path.resolve().is_relative_to(venv_dir):
        return False
    if venv_dir.is_dir() and _still_exposed_by(venv_dir, target):
        return True
    return _backup_preserves_link(venv_dir, target) or (venv_dir.is_dir() and _still_exposed_by(venv_dir, target))


def _still_exposed_by(venv_dir: Path, target: Path) -> bool:
    # pipx before 1.18.0 kept the link when a new release dropped the app, so a resource the venv's metadata no longer
    # lists is a left-over, not a file an installer is rewriting
    metadata: Final[PipxMetadata] = PipxMetadata(venv_dir)
    if metadata.read_metadata_version is None:  # unreadable metadata can't prove the link stale
        return True
    return any(
        resource.resolve() == target
        for package in (metadata.main_package, *metadata.injected_packages.values())
        for resource in (
            *package.app_paths_to_expose,
            *package.man_paths_to_expose,
            *package.completion_paths_to_expose,
        )
    )


def _backup_preserves_link(venv_dir: Path, target: Path) -> bool:
    from pipx.commands.transaction import find_reinstall_backup  # ruff:ignore[import-outside-top-level]  # used only for a dangling link

    try:
        pending: Final[tuple[Path, Path] | None] = find_reinstall_backup(venv_dir)
    except PipxError:
        return True
    return pending is not None and _still_exposed_by(pending[1], target)


def _summary_source_matches(destination: Path, source: Path) -> bool:
    try:
        owner: Final[Path] = source.parent.resolve() / source.name
        if destination.is_symlink():
            return destination.exists() and _link_target(destination) == owner
        return copy_source(destination) == owner
    except (OSError, RuntimeError):  # Path.resolve() raises RuntimeError on symlink loops before Python 3.13
        return False


def _link_target(link: Path) -> Path:
    # with UV_LINK_MODE=symlink the venv's own file links on into uv's cache, so only the first hop names the venv
    target: Final[Path] = link.parent / _without_extended_prefix(str(link.readlink()))
    return target.parent.resolve() / target.name


def _warn_kept_link(symlink_path: Path, path: Path, *, exists: bool) -> None:
    try:
        target: Final[Path] = symlink_path.resolve() if exists else symlink_path.readlink()
    # another task or pipx run changed the link after the caller checked it; RuntimeError is a symlink loop before 3.13
    except (OSError, RuntimeError):
        _LOGGER.warning(
            pipx_wrap(
                f"{HAZARD}  {symlink_path!s} changed while pipx checked it; pipx did not link it to {path!s}.",
                subsequent_indent=" " * 4,
                stream=sys.stderr,
            )
        )
        return
    _LOGGER.warning(
        pipx_wrap(
            f"""
            {HAZARD}  File exists at {symlink_path!s} and points
            to {escape_control_chars(str(target))}{"" if exists else ", which is missing"}. pipx leaves it in
            place instead of linking it to {path!s}.
            """,
            subsequent_indent=" " * 4,
            stream=sys.stderr,
        )
    )


def _link(symlink_path: Path, path: Path, *, occupied: bool) -> bool:
    if occupied:
        with TemporaryDirectory(dir=symlink_path.parent) as directory:
            (staged := Path(directory) / "link").symlink_to(path)
            staged.replace(symlink_path)
        return True
    try:
        symlink_path.symlink_to(path)
    except FileExistsError:
        # another task or pipx run took the name after the caller checked it; if the name still looks free, checking
        # again would loop, so let the error through
        if symlink_path.is_symlink() or symlink_path.exists():
            return False
        raise
    return True


def _copy_package_resource(source: Path, resolved: Path, destination: Path, *, force: bool) -> Path | None:
    if publish_copy(source, resolved, destination, replace=force and can_replace_exposed_resource(destination)):
        return None
    _LOGGER.warning("%s  File exists at %s and belongs to another source.", HAZARD, destination)
    return destination


def _remove_resource_named_before_last_dot(dest_dir: Path, path: Path, suffix: str) -> None:
    new_name: Final[str] = add_suffix(path.name, suffix)
    source: Final[Path] = path.parent.resolve() / path.name
    for legacy in (dest_dir / name for name in exposed_app_names(path.name, suffix) - {new_name}):
        if (
            _can_remove_resource(legacy)
            and (_link_target(legacy) if legacy.is_symlink() else copy_source(legacy)) == source
        ):
            legacy.unlink()
            _LOGGER.warning(
                "%s  Renamed %s to %s, as pipx now puts --suffix at the end of app names", HAZARD, legacy.name, new_name
            )


def exposed_app_names(name: str, suffix: str) -> set[str]:
    """Return the names an app is exposed under, with and without its suffix.

    :param name: the name of the app.
    :param suffix: the suffix added to the exposed name.
    :returns: the exposed names.
    """
    # pipx 1.17.14 and earlier put the suffix before the last dot (pip3@1.12 for pip3.12), and an app exposed back then
    # keeps that name until pipx exposes it again
    app: Final[Path] = Path(name)
    return {add_suffix(name, suffix), f"{app.stem}{suffix}{app.suffix}"}


def _remove_refused_copies(directory: Path, refused: set[Path]) -> None:
    if refused and directory.is_dir():
        # Older copies can retain a different basename even after the environment's app symlink changes.
        for destination in directory.iterdir():
            if (source := copy_source(destination)) is not None and source in refused:
                _skip_refused_app(destination, source)


@contextmanager
def force_replaces_only(
    resource_paths: Iterable[Path], *, replace_dangling: Iterable[Path] | None = None
) -> Generator[None]:
    """Let the enclosed exposures replace the given resource paths.

    :param resource_paths: the paths a rebuild may replace.
    :param replace_dangling: limit dangling-link replacement to these paths, or ``None`` for normal ownership checks.
    :yields: nothing, while the enclosed block runs.
    """
    # a rebuild forces only to refresh its own exposed files, not to take names install left with their owner
    allowed: Final[frozenset[Path]] = frozenset(resource_paths)
    previous: Final[frozenset[Path] | None] = _REPLACEABLE_RESOURCES.get()
    token: Final[Token[frozenset[Path] | None]] = _REPLACEABLE_RESOURCES.set(
        allowed if previous is None else allowed & previous
    )
    dangling_previous: Final[frozenset[Path] | None] = _REPLACEABLE_DANGLING.get()
    dangling: Final[frozenset[Path] | None] = None if replace_dangling is None else frozenset(replace_dangling)
    dangling_token: Final[Token[frozenset[Path] | None]] = _REPLACEABLE_DANGLING.set(
        dangling_previous
        if dangling is None
        else dangling
        if dangling_previous is None
        else dangling & dangling_previous
    )
    try:
        yield
    finally:
        _REPLACEABLE_DANGLING.reset(dangling_token)
        _REPLACEABLE_RESOURCES.reset(token)


def remove_stale_venv_resources(
    previous_resource_paths: set[Path],
    venv: Venv,
    local_bin_dir: Path,
    local_man_dir: Path,
) -> None:
    """Remove the resources a package no longer exposes.

    Only paths the environment still owns are removed, so a file another package or the user put there stays.

    :param previous_resource_paths: the resource paths exposed before the change.
    :param venv: the environment of the package.
    :param local_bin_dir: the directory the apps are exposed in.
    :param local_man_dir: the directory the man pages are exposed in.
    """
    stale: Final[set[Path]] = previous_resource_paths - get_expected_venv_resource_paths(
        venv, local_bin_dir, local_man_dir
    )
    if not stale:
        return

    def remove() -> None:
        # Check ownership when publication reaches this change so another package's file stays in place.
        for path in sorted(drop_links_taken_over(stale, venv.root)):
            safe_unlink(path)

    if not _defer_resource_action(remove):
        remove()


def get_expected_venv_resource_paths(venv: Venv, local_bin_dir: Path, local_man_dir: Path) -> set[Path]:
    """Return the resource paths an environment should expose.

    :param venv: the environment.
    :param local_bin_dir: the directory the apps are exposed in.
    :param local_man_dir: the directory the man pages are exposed in.
    :returns: the expected resource paths.
    """
    if not venv.pipx_metadata.exposure_enabled:
        return set()
    packages = venv.package_metadata.values()
    paths: Final[set[Path]] = _expected_resource_paths(venv.pipx_metadata, packages, local_bin_dir, local_man_dir)
    for package in packages:
        for path in package.app_paths_to_expose:
            if not path.is_symlink():
                continue
            with suppress(OSError, RuntimeError, ValueError):
                destination: Final[Path] = local_bin_dir / add_suffix(path.resolve().name, package.exposure.suffix)
                copies: Final[bool] = local_bin_dir.is_dir() and not can_symlink(local_bin_dir)
                if copies or copy_source(destination) == path.parent.resolve() / path.name:
                    paths.add(destination)
    return paths


def drop_links_taken_over(resource_paths: set[Path], *venv_dirs: Path) -> set[Path]:
    """Return the resource paths that still belong to the given environments.

    :param resource_paths: the paths gathered for the environments.
    :param venv_dirs: the environments whose ownership is checked.
    :returns: the paths whose links or recorded sources belong to an environment.
    """
    # a link dangles while its venv is rebuilt or its package uninstalled, and the next package claiming a dangling name
    # takes it, so a path gathered before then is still the venv's only if it links into the venv
    venv_roots: Final[list[Path]] = [venv_dir.resolve() for venv_dir in venv_dirs]
    return {
        path
        for path in resource_paths
        if _can_remove_resource(path)
        and (
            any(_link_target(path).is_relative_to(venv_root) for venv_root in venv_roots)
            if path.is_symlink()
            else (source := copy_source(path)) is not None
            and any(source.is_relative_to(venv_root) for venv_root in venv_roots)
        )
    }


def get_venv_summary(
    venv_dir: Path,
    *,
    package_name: str | None = None,
    new_install: bool = False,
    include_injected: bool = False,
) -> tuple[str, VenvProblems]:
    """Summarize an environment for the list output.

    :param venv_dir: the directory of the environment.
    :param package_name: the package to summarize, the main package when omitted.
    :param new_install: whether the environment was just installed.
    :param include_injected: whether to list the injected packages.
    :returns: the summary, or the health warning when the environment has problems, with the problems found.
    """
    venv: Final[Venv] = Venv(venv_dir)

    if package_name is None:
        package_name = venv.main_package_name

    venv_problems, warning_message = venv_health_check(venv, package_name)
    if venv_problems.any_():
        return (warning_message, venv_problems)
    return (
        _get_list_output(venv, package_name, new_install=new_install, include_injected=include_injected),
        venv_problems,
    )


def venv_health_check(venv: Venv, package_name: str | None = None) -> tuple[VenvProblems, str]:
    """Check an environment for problems that stop it from being used.

    :param venv: the environment to check.
    :param package_name: the package to check, the main package when omitted.
    :returns: the problems found and the warning to show, empty when the environment is healthy.
    """
    venv_dir: Final[Path] = venv.root
    python_path: Final[Path] = venv.python_path.resolve()

    if package_name is None:
        package_name = venv.main_package_name

    safe_venv_name: Final[str] = escape_control_chars(venv_dir.name)
    if not python_path.is_file():
        return (
            VenvProblems(invalid_interpreter=True),
            (
                f"   package {RED(BOLD(safe_venv_name))} has invalid interpreter"
                f" {escape_control_chars(str(python_path))}\r{HAZARD}"
            ),
        )
    # the metadata is owner-only as it can hold index credentials, so another user sees a --global environment this way
    metadata_file: Final[Path] = venv_dir / PIPX_INFO_FILENAME
    if not venv.package_metadata and metadata_file.exists() and not os.access(metadata_file, os.R_OK):
        return (
            VenvProblems(unreadable_metadata=True),
            f"   package {RED(BOLD(safe_venv_name))} has pipx metadata this user cannot read.\r{HAZARD}",
        )
    if not venv.package_metadata:
        return (
            VenvProblems(missing_metadata=True),
            f"   package {RED(BOLD(safe_venv_name))} has no internal pipx metadata.\r{HAZARD}",
        )
    if venv_dir.name != canonicalize_name(venv_dir.name):
        return (
            VenvProblems(bad_venv_name=True),
            f"   package {RED(BOLD(safe_venv_name))} needs its internal data updated.\r{HAZARD}",
        )
    if not venv.package_metadata[package_name].package_version:
        return (
            VenvProblems(not_installed=True),
            (
                f"   package {RED(BOLD(escape_control_chars(package_name)))} {RED('is not installed')}"
                f" in the venv {safe_venv_name}\r{HAZARD}"
            ),
        )
    return (VenvProblems(), "")


@dataclass(frozen=True, slots=True, kw_only=True)
class VenvProblems:
    """Flags for the problems an environment can have.

    :param bad_venv_name: whether the environment directory has a name pipx does not accept.
    :param invalid_interpreter: whether the interpreter of the environment cannot be used.
    :param missing_metadata: whether the environment has no metadata record.
    :param unreadable_metadata: whether the metadata record cannot be read.
    :param not_installed: whether the package is not installed in the environment.
    """

    bad_venv_name: bool = False
    invalid_interpreter: bool = False
    missing_metadata: bool = False
    unreadable_metadata: bool = False
    not_installed: bool = False

    def any_(self) -> bool:
        """Return whether any problem is set.

        :returns: True when at least one flag is set.
        """
        return any(getattr(self, field.name) for field in fields(self))

    def or_(self, venv_problems: VenvProblems) -> VenvProblems:
        """Merge the problems of two instances.

        :param venv_problems: the problems to merge with these.
        :returns: the problems set in either instance.
        """
        return VenvProblems(**{
            field.name: getattr(self, field.name) or getattr(venv_problems, field.name) for field in fields(self)
        })


def _get_list_output(venv: Venv, package_name: str, *, new_install: bool, include_injected: bool) -> str:
    package_metadata: Final[PackageInfo] = venv.package_metadata[package_name]
    python_version: Final[str | None] = venv.pipx_metadata.python_version
    standalone: Final[str] = (
        " (standalone)" if _is_standalone_interpreter(venv.pipx_metadata.source_interpreter) else ""
    )
    suffix: Final[str] = (
        f" ({BOLD(shlex.quote(escape_control_chars(f'{package_name}{package_metadata.exposure.suffix}')))})"
        if package_metadata.exposure.suffix
        else ""
    )
    output: Final[list[str]] = [
        (
            f"  {'installed' if new_install else ''} package {BOLD(shlex.quote(escape_control_chars(package_name)))}"
            f" {BOLD(escape_control_chars(package_metadata.package_version))}{suffix}, installed using "
            f"{escape_control_chars(python_version) if python_version is not None else ''}{standalone}"
        )
    ]

    if venv.pipx_metadata.exposure_enabled:
        exposed_binary_names, unavailable_binary_names, exposed_man_pages, unavailable_man_pages = (
            _get_exposed_resource_names(venv, package_metadata, new_install=new_install)
        )
        if new_install and (exposed_binary_names or unavailable_binary_names):
            output.append("  These apps are now available")
        output.extend(f"    - {escape_control_chars(name)}" for name in exposed_binary_names)
        output.extend(
            f"    - {RED(escape_control_chars(name))} (symlink missing or pointing to unexpected location)"
            for name in unavailable_binary_names
        )
        if new_install and (exposed_man_pages or unavailable_man_pages):
            output.append("  These manual pages are now available")
        output.extend(f"    - {escape_control_chars(name)}" for name in exposed_man_pages)
        output.extend(
            f"    - {RED(escape_control_chars(name))} (symlink missing or pointing to unexpected location)"
            for name in unavailable_man_pages
        )
        if not new_install:
            output.extend(_list_completion_lines(venv))
    else:
        output.append("    apps and manual pages are not exposed")
    if include_injected and (injected_packages := venv.pipx_metadata.injected_packages):
        output.append("    Injected Packages:")
        output.extend(
            f"      - {escape_control_chars(name)} {escape_control_chars(injected_packages[name].package_version)}"
            for name in injected_packages
        )
    return "\n".join(output)


def _is_standalone_interpreter(source_interpreter: Path | None) -> bool:
    if source_interpreter is None or not source_interpreter.is_absolute():
        return False
    source: Final[Path | None] = resolve_recorded_path(source_interpreter)
    cache: Final[Path | None] = resolve_recorded_path(CTX.standalone_python_cachedir)
    return source is not None and cache is not None and cache in source.parents


def resolve_recorded_path(path: Path) -> Path | None:
    """Resolve a path recorded in an environment's metadata.

    :param path: the recorded path, which may no longer exist.
    :returns: the resolved path, or None when it cannot be resolved.
    """
    try:
        try:
            return path.resolve(strict=True)
        except FileNotFoundError:
            # The environment can outlive the Python installation recorded in its metadata.
            return path.resolve()
    except (OSError, RuntimeError, ValueError):
        return None


def _get_exposed_resource_names(
    venv: Venv,
    package_metadata: PackageInfo,
    *,
    new_install: bool,
) -> _ExposedResourceNames:
    if new_install:
        exposed_apps = _installed_resource_paths(
            "app", CTX.bin_dir, package_metadata.app_paths_to_expose, suffix=package_metadata.exposure.suffix
        )
        exposed_pages = _installed_resource_paths("man", CTX.man_dir, package_metadata.man_paths_to_expose)
    else:
        resource_packages: Final[tuple[PackageInfo, ...]] = tuple(
            metadata for metadata in venv.package_metadata.values() if metadata.exposure.include_apps
        )
        exposed_apps = get_exposed_paths_for_package(venv.bin_path, CTX.bin_dir, group_app_paths(resource_packages))
        man_paths: Final[list[Path]] = [path for metadata in resource_packages for path in metadata.man_paths_to_expose]
        exposed_pages = set().union(
            *(
                get_exposed_man_paths_for_package(venv.man_path / section, CTX.man_dir / section, man_paths)
                for section in MAN_SECTIONS
            )
        )
    exposed_binary_names: Final[list[str]] = sorted(path.name for path in exposed_apps)
    exposed_binary_set: Final[set[str]] = set(exposed_binary_names)
    unavailable_binary_names: Final[list[str]] = sorted({
        add_suffix(name, package_metadata.exposure.suffix)
        for name in package_metadata.resources.apps
        if not exposed_app_names(name, package_metadata.exposure.suffix) & exposed_binary_set
    })
    exposed_man_pages: Final[list[str]] = sorted(str(path.relative_to(CTX.man_dir)) for path in exposed_pages)
    unavailable_man_pages: Final[list[str]] = sorted(set(package_metadata.resources.man_pages) - set(exposed_man_pages))
    return _ExposedResourceNames(
        exposed_binary_names=exposed_binary_names,
        unavailable_binary_names=unavailable_binary_names,
        exposed_man_pages=exposed_man_pages,
        unavailable_man_pages=unavailable_man_pages,
    )


def _installed_resource_paths(resource_type: str, local_dir: Path, paths: list[Path], *, suffix: str = "") -> set[Path]:
    # A retained launcher from this venv can occupy the name another package just tried to expose.
    exposed: Final[set[Path]] = set()
    for path in paths:
        source: Final[Path] = path.resolve()
        directory: Final[Path] = _resource_destination_dir(resource_type, local_dir, source)
        if not directory.is_dir():
            continue
        symlinks: Final[bool] = can_symlink(directory)
        exposed.update(
            destination
            for name in exposed_app_names((path if symlinks else source).name, suffix)
            if _summary_source_matches(destination := directory / name, path)
        )
    return exposed


def get_exposed_paths_for_package(
    venv_resource_path: Path,
    local_resource_dir: Path,
    package_resource_paths: Mapping[str, Sequence[Path]] | None = None,
) -> set[Path]:
    """Return the resources of a package that are exposed in the local directory.

    :param venv_resource_path: the directory of the resources in the environment.
    :param local_resource_dir: the directory the resources are exposed in.
    :param package_resource_paths: the recorded resource names and their sources, when available.
    :returns: the exposed paths that belong to the environment.
    """
    if not local_resource_dir.is_dir():
        return set()

    scan: Final[_ResourceDirScan] = _scan_resource_dir(local_resource_dir)
    owner: Final[tuple[int, int] | Path | None] = _directory_key_or_none(venv_resource_path) if scan.links else None
    links: Final[set[Path]] = (
        {
            path
            for path, source_name in scan.links.get(owner, {}).items()
            if package_resource_paths is None
            or any(source.name == source_name for source in package_resource_paths.get(path.name, ()))
        }
        if owner is not None
        else set()
    )
    if not scan.copies:
        return links
    directory: Final[str] = str(venv_resource_path.resolve())
    sources: Final[set[str]] = {path.name for paths in (package_resource_paths or {}).values() for path in paths}
    return links | {
        destination
        for destination in scan.copies.get(directory, ())
        if (source := copy_source(destination)) is not None
        and str(source.parent) == directory
        and (package_resource_paths is None or source.name in sources)
    }


def _scan_resource_dir(local_resource_dir: Path) -> _ResourceDirScan:
    if (scans := _RESOURCE_DIR_SCANS.get()) is None:
        return _build_resource_dir_scan(local_resource_dir)
    if local_resource_dir not in scans:
        scans[local_resource_dir] = _build_resource_dir_scan(local_resource_dir)
    return scans[local_resource_dir]


def _build_resource_dir_scan(local_resource_dir: Path) -> _ResourceDirScan:
    links: Final[dict[tuple[int, int] | Path, dict[Path, str]]] = {}
    copies: Final[dict[str, set[Path]]] = {}
    symlinks: Final[bool] = can_symlink(local_resource_dir)
    for destination in local_resource_dir.iterdir():
        if destination.is_symlink():
            if symlinks:
                with suppress(OSError, RuntimeError):
                    # Only the first hop identifies the environment when uv links its installed files to a cache.
                    target = _link_target(destination)
                    if (owner := _directory_key_or_none(target.parent)) is not None:
                        links.setdefault(owner, {})[destination] = target.name
        elif (source := copy_source(destination)) is not None:
            copies.setdefault(str(source.parent), set()).add(destination)
    return _ResourceDirScan(links=links, copies=copies)


@dataclass(frozen=True, slots=True, kw_only=True)
class _ResourceDirScan:
    links: dict[tuple[int, int] | Path, dict[Path, str]]
    copies: dict[str, set[Path]]


def _directory_key_or_none(path: Path) -> tuple[int, int] | Path | None:
    try:
        return _directory_id(path)
    except FileNotFoundError:
        # an interrupted reinstall leaves links into an environment directory that is gone, so match those by path
        return path.resolve()
    except OSError:
        return None


def _directory_id(path: Path) -> tuple[int, int]:
    # the identity Path.samefile compares, so a venv reached through a different spelling still matches
    return (stat := path.stat()).st_dev, stat.st_ino


def group_app_paths(packages: Iterable[PackageInfo]) -> dict[str, list[Path]]:
    """Group the app paths that packages expose by the name each one is exposed under.

    :param packages: the packages whose apps pipx exposes.
    :returns: the paths of each exposed name.
    """
    named: Final[list[tuple[str, Path]]] = []
    for package in packages:
        for path in package.app_paths_to_expose:
            named.extend((name, path) for name in exposed_app_names(path.name, package.exposure.suffix))
    return group_resource_paths(named)


def group_resource_paths(resource_paths: Iterable[tuple[str, Path]]) -> dict[str, list[Path]]:
    """Group resource paths by the name each one is exposed under.

    :param resource_paths: the name and the path of each resource.
    :returns: the paths of each name, in the order they were given.
    """
    grouped: Final[dict[str, list[Path]]] = {}
    for name, path in resource_paths:
        grouped.setdefault(name, []).append(path)
    return grouped


def get_exposed_man_paths_for_package(
    venv_man_path: Path,
    local_man_dir: Path,
    package_man_paths: Sequence[Path],
) -> set[Path]:
    """Return the man pages of a package that pipx exposes in the local man directory.

    :param venv_man_path: the man section directory of the environment.
    :param local_man_dir: the man directory that pipx exposes pages in.
    :param package_man_paths: the man pages the package provides.
    :returns: the paths of the man pages to expose.
    """
    return get_exposed_paths_for_package(
        venv_man_path,
        local_man_dir,
        group_resource_paths((path.name, path) for path in package_man_paths if path.parent.name == venv_man_path.name),
    )


class _ExposedResourceNames(NamedTuple):
    exposed_binary_names: list[str]
    unavailable_binary_names: list[str]
    exposed_man_pages: list[str]
    unavailable_man_pages: list[str]


def _list_completion_lines(venv: Venv) -> list[str]:
    packages = venv.package_metadata.values()
    expected = {name for package in packages for name in package.completions_to_expose}
    if not expected:
        return []

    exposed: set[str] = set()
    for package in packages:
        for source in package.completion_paths_to_expose:
            name = f"{source.parent.parent.name}/{source.parent.name}/{source.name}"
            if name in expected and _resource_is_exposed(CTX.completion_dir / name, source):
                exposed.add(name)
    return [
        "    Shell completions:",
        *(f"      - {escape_control_chars(name)}" for name in sorted(exposed)),
        *(
            f"      - {RED(escape_control_chars(name))} (missing or pointing to unexpected location)"
            for name in sorted(expected - exposed)
        ),
    ]


def _resource_is_exposed(destination: Path, source: Path) -> bool:
    try:
        if not destination.is_file() or not source.is_file():
            return False
        if destination.is_symlink():
            return _link_target(destination) == source.parent.resolve() / source.name
        return copy_source(destination) == source.parent.resolve() / source.name
    except (OSError, RuntimeError):  # Path.resolve() raises RuntimeError on symlink loops before Python 3.13
        return False


def unavailable_shared_resources(metadata: PipxMetadata, local_man_dir: Path) -> set[Path]:
    """Find missing manual pages and completions, whose names do not take an environment suffix.

    :param metadata: the environment's installation record.
    :param local_man_dir: the directory for manual pages.
    :returns: destinations missing or pointing to the wrong source.
    """
    if not metadata.exposure_enabled:
        return set()
    unavailable: Final[set[Path]] = set()
    for package in (metadata.main_package, *metadata.injected_packages.values()):
        for kind, directory, paths in (
            ("man", local_man_dir, package.man_paths_to_expose),
            ("completion", CTX.completion_dir, package.completion_paths_to_expose),
        ):
            for source in paths:
                destination: Final[Path] = _resource_destination_dir(kind, directory, source) / source.name
                if not _resource_is_exposed(destination, source):
                    unavailable.add(destination)
    return unavailable


def exposed_app_launchers(venv: Venv) -> dict[Path, AppLauncher]:
    """Capture existing launchers that match the environment's recorded app paths.

    :param venv: the environment before the installer replaces its apps.
    :returns: the matching launchers, their candidate sources, and their file identities.
    """
    if not venv.pipx_metadata.exposure_enabled:
        return {}
    source_dir: Final[Path] = venv.bin_path.resolve()
    launchers: Final[dict[Path, AppLauncher]] = {}
    for name, paths in _launcher_sources_by_name(venv).items():
        if Path(name).name != name:
            continue
        destination: Final[Path] = CTX.bin_dir / name
        with suppress(OSError, RuntimeError, ValueError):
            identity: Final[_LauncherIdentity] = _launcher_identity(destination)
            sources: set[Path] = {source_dir / path.name for path in paths if path.parent.resolve() == source_dir}
            if destination.is_symlink():
                sources.intersection_update({_link_target(destination)})
            elif (source := copy_source(destination)) is not None:
                sources.intersection_update({source})
            else:
                continue
            if sources and _launcher_identity(destination) == identity:
                launchers[destination] = AppLauncher(frozenset(sources), identity)
    return launchers


def _launcher_sources_by_name(venv: Venv) -> dict[str, list[Path]]:
    packages = venv.package_metadata.values()
    sources: Final[dict[str, list[Path]]] = group_app_paths(packages)
    for package in packages:
        for path in package.app_paths_to_expose:
            with suppress(OSError, RuntimeError, ValueError):
                if path.is_symlink() and (resolved := path.resolve()).name != path.name:
                    sources.setdefault(add_suffix(resolved.name, package.exposure.suffix), []).append(path)
    return sources


def _launcher_identity(path: Path) -> _LauncherIdentity:
    info: Final[os.stat_result] = path.lstat()
    return _LauncherIdentity(info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns, info.st_ctime_ns)


class _LauncherIdentity(NamedTuple):
    device: int
    inode: int
    size: int
    modified_at: int
    changed_at: int


@dataclass(frozen=True, slots=True)
class AppLauncher:
    """An exposed launcher captured before the installer changes its environment.

    :param sources: the recorded sources that match the exposed launcher.
    :param identity: the exposed file's identity before the installer runs.
    """

    sources: frozenset[Path]
    identity: _LauncherIdentity


def remove_dropped_app_launchers(venv: Venv, launchers: dict[Path, AppLauncher]) -> None:
    """Remove only unchanged launchers that no longer point to a recorded app.

    :param venv: the environment after its metadata was refreshed.
    :param launchers: the launchers recorded before the installer ran.
    """
    current: Final[dict[str, list[Path]]] = _launcher_sources_by_name(venv)
    dropped: Final[set[Path]] = set()
    for destination, launcher in launchers.items():
        with suppress(OSError, RuntimeError, ValueError):
            sources: Final[set[Path]] = {
                path.parent.resolve() / path.name for path in current.get(destination.name, ())
            }
            if launcher.sources.isdisjoint(sources) and _launcher_identity(destination) == launcher.identity:
                dropped.add(destination)
    with suppress(AttributeError, OSError, RuntimeError, TypeError, ValueError):
        for destination in drop_links_taken_over(dropped, venv.root):
            with suppress(OSError):
                if _launcher_identity(destination) == launchers[destination].identity:
                    safe_unlink(destination)


def validate_expected_apps(venv: Venv, package_name: str, expected_apps: Sequence[str]) -> None:
    """Check that a package provides the apps it is expected to.

    :param venv: the environment of the package.
    :param package_name: the package the expected apps belong to, named as the environment records it.
    :param expected_apps: the app names the package must provide, nothing is checked when empty.
    :raises PipxError: when an expected app is missing.
    """
    if not expected_apps:
        return

    package: Final[PackageInfo] = venv.package_metadata[package_name]
    available_apps: Final[list[str]] = sorted({
        app[:-4] if WINDOWS and app.lower().endswith(".exe") else app for app in package.apps_to_expose
    })
    if missing_apps := sorted(set(expected_apps) - set(available_apps)):
        msg: Final[str] = (
            f"Package {package_name} does not provide expected {'app' if len(missing_apps) == 1 else 'apps'} "
            f"{', '.join(missing_apps)}. "
            f"Available apps: {', '.join(available_apps) or 'none'}."
        )
        raise PipxError(msg)


def resolve_skipped_environments(names: Iterable[str], skip: Sequence[str]) -> frozenset[str]:
    """Return the environment directories selected by ``--skip``.

    An exact directory name always matches. A token that is not a directory name matches the one environment whose
    normalized name is the same, so ``--skip my-tool`` still selects a lone legacy directory ``my_tool``. When that
    legacy directory and ``my-tool`` both exist, only the exact name selects one of them.

    :param names: the environment directory names that exist.
    :param skip: the ``--skip`` values, as typed.
    :returns: the directory names to leave out.
    """
    present: Final[set[str]] = set(names)
    skipped: set[str] = set()
    for token in skip:
        if token in present:
            skipped.add(token)
            continue
        canonical: Final[str] = canonicalize_name(token)
        matches: Final[list[str]] = [name for name in present if canonicalize_name(name) == canonical]
        if len(matches) == 1:
            skipped.add(matches[0])
    return frozenset(skipped)


def validate_suffix(suffix: str) -> str:
    """Return the suffix when it is safe to use in exposed file names.

    :param suffix: the suffix to check.
    :returns: the suffix.
    :raises PipxError: when the suffix holds characters outside letters, digits and ``._@+-``.
    """
    # pipx splices a suffix straight into an exposed file name, so anything but a portable character set could steer the
    # destination out of PIPX_BIN_DIR or PIPX_MAN_DIR
    if _SAFE_SUFFIX.fullmatch(suffix) is None:
        msg: Final[str] = (
            f"Invalid suffix {suffix!r}. Use only letters, digits, and the characters . _ - + @ so exposed file "
            f"names stay inside pipx's directories."
        )
        raise PipxError(msg)
    return suffix


def locked_package_message(package_name: str) -> str:
    """Return the message for a locked package that is not upgraded.

    :param package_name: the name of the locked package.
    :returns: the message.
    """
    return f"Not upgrading locked package {package_name}. Update its lock file and run `pipx reinstall {package_name}`."


def get_venv_package_infos(venv: Venv) -> tuple[PackageInfo, ...] | None:
    """Return the packages of an environment, or None when they cannot be read.

    :param venv: the environment.
    :returns: the packages, or None when the environment has no readable interpreter or metadata.
    """
    if venv.pipx_metadata.main_package.package is not None:
        return tuple(venv.package_metadata.values())
    if not venv.python_path.is_file():
        return None
    try:
        venv_metadata: Final[VenvMetadata] = venv.get_venv_metadata_for_package(venv.root.name, set())
    except PipxError as error:
        # an environment that cannot report its packages is still removable, from the links that point into it
        _LOGGER.warning("%s  Unable to inspect %s, removing it anyway: %s", HAZARD, venv.name, error)
        return None
    return (
        PackageInfo(
            package=venv.root.name,
            package_or_url="",
            pip_args=[],
            exposure=ExposureOptions(),
            resources=replace(
                venv_metadata.resources,
                completions=[],
                completion_paths=[],
                completions_of_dependencies=[],
                completion_paths_of_dependencies={},
            ),
            package_version=venv_metadata.package_version,
        ),
    )


def get_venv_resource_paths(
    resource_type: Literal["app", "man", "completion"],
    venv_resource_path: Path,
    local_resource_dir: Path,
    package_infos: tuple[PackageInfo, ...] | None,
) -> set[Path]:
    """Return the resource paths an environment exposes for one resource type.

    :param resource_type: the kind of resource, ``app``, ``man`` or ``completion``.
    :param venv_resource_path: the directory of the resources in the environment.
    :param local_resource_dir: the directory the resources are exposed in.
    :param package_infos: the packages of the environment, or None to match the exposed links instead.
    :returns: the resource paths.
    """
    if package_infos is not None:
        get_package_resource_paths: Final[Callable[[PackageInfo, Path, Path], set[Path]]] = {
            "app": get_package_bin_dir_app_paths,
            "man": get_package_man_paths,
            "completion": get_package_completion_paths,
        }[resource_type]
        return set().union(
            *(
                get_package_resource_paths(package_info, venv_resource_path, local_resource_dir)
                for package_info in package_infos
            )
        )

    return get_exposed_paths_for_package(venv_resource_path, local_resource_dir)


def get_package_bin_dir_app_paths(package_info: PackageInfo, venv_bin_path: Path, local_bin_dir: Path) -> set[Path]:
    """Return the apps of a package that are exposed in the local bin directory.

    :param package_info: the metadata of the installed package whose apps are exposed.
    :param venv_bin_path: the bin directory of the environment.
    :param local_bin_dir: the directory the apps are exposed in.
    :returns: the exposed app paths.
    """
    return get_exposed_paths_for_package(venv_bin_path, local_bin_dir, group_app_paths((package_info,)))


def get_package_man_paths(package_info: PackageInfo, venv_man_path: Path, local_man_dir: Path) -> set[Path]:
    """Return the man pages of a package that are exposed in the local man directory.

    :param package_info: the metadata of the installed package whose man pages are exposed.
    :param venv_man_path: the man directory of the environment.
    :param local_man_dir: the directory the man pages are exposed in.
    :returns: the exposed man page paths.
    """
    return get_exposed_man_paths_for_package(venv_man_path, local_man_dir, package_info.man_paths_to_expose)


def get_package_completion_paths(
    package_info: PackageInfo,
    venv_completion_path: Path,
    local_completion_dir: Path,
) -> set[Path]:
    """Return the completions of a package that are exposed in the local completion directory.

    :param package_info: the metadata of the installed package whose completions are exposed.
    :param venv_completion_path: the completion directory of the environment.
    :param local_completion_dir: the directory the completions are exposed in.
    :returns: the exposed completion paths.
    """
    return get_exposed_paths_for_package(
        venv_completion_path,
        local_completion_dir,
        group_resource_paths((path.name, path) for path in package_info.completion_paths_to_expose),
    )


__all__ = [
    "AppLauncher",
    "VenvProblems",
    "add_suffix",
    "can_replace_exposed_resource",
    "can_symlink",
    "defer_post_install_actions",
    "drop_links_taken_over",
    "expose_package_resources",
    "expose_resources_globally",
    "expose_shared_resources_in_order",
    "exposed_app_launchers",
    "exposed_app_names",
    "force_replaces_only",
    "get_expected_venv_resource_paths",
    "get_exposed_man_paths_for_package",
    "get_exposed_paths_for_package",
    "get_package_bin_dir_app_paths",
    "get_package_completion_paths",
    "get_package_man_paths",
    "get_venv_package_infos",
    "get_venv_resource_paths",
    "get_venv_summary",
    "group_app_paths",
    "group_resource_paths",
    "is_venv_resource_path",
    "locked_package_message",
    "package_name_from_spec",
    "remove_dropped_app_launchers",
    "remove_stale_venv_resources",
    "resolve_recorded_path",
    "resolve_skipped_environments",
    "reuse_resource_dir_scans",
    "run_post_install_actions",
    "shareable_paths",
    "unavailable_shared_resources",
    "validate_expected_apps",
    "validate_suffix",
    "venv_health_check",
]
