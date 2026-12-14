from __future__ import annotations

from pipx.colors import BOLD
from pipx.constants import (
    COMPLETION_SECTIONS,
    EXIT_CODE_OK,
    EXIT_CODE_UNINJECT_ERROR,
    MAN_SECTIONS,
)
from pipx.emojis import STARS

__lazy_modules__ = [
    "packaging.utils",
    "pathlib",
    "pipx.commands.common",
    "pipx.commands.inject",
    "pipx.package_specifier",
    "pipx.paths",
    "pipx.redact",
    "pipx.trash",
    "pipx.venv",
    "pipx.venv_inspect",
    "pipx.wrap",
]

import logging
from pathlib import Path
from typing import TYPE_CHECKING, Final

from packaging.utils import canonicalize_name

from pipx.commands.common import (
    drop_links_taken_over,
    exposed_app_names,
    get_expected_venv_resource_paths,
    get_package_bin_dir_app_paths,
    get_package_completion_paths,
    get_package_man_paths,
)
from pipx.commands.inject import (
    InjectionData,
    InjectionPackage,
    InjectionStatus,
)
from pipx.package_specifier import get_extras
from pipx.paths import CTX
from pipx.redact import redact_url_credentials
from pipx.result import OperationError, OperationResult, OutputLevel, OutputMessage, OutputStream
from pipx.trash import safe_unlink
from pipx.venv import Venv
from pipx.venv_inspect import (
    fetch_info_in_venv,
    get_distributions_by_name,
    get_package_dependencies,
    get_required_dependency_names,
)
from pipx.wrap import unwrapped

if TYPE_CHECKING:
    from importlib import metadata

    from pipx.options import UninjectOptions
    from pipx.pipx_metadata_file import PackageInfo

_LOGGER: Final[logging.Logger] = logging.getLogger(__name__)


def uninject(venv_dir: Path, dependencies: list[str], options: UninjectOptions) -> OperationResult[InjectionData]:
    """Remove dependencies that were injected into an environment.

    :param venv_dir: the directory of the environment.
    :param dependencies: the names of the packages to remove.
    :param options: the options of the removal.
    :returns: the result listing the removed packages, and the failures.
    """
    if not venv_dir.is_dir() or next(venv_dir.iterdir(), None) is None:
        return _uninject_failure(
            venv_dir.name,
            None,
            f"Virtual environment {venv_dir.name} does not exist.",
            stream=OutputStream.STDERR,
        )

    venv: Final[Venv] = Venv(venv_dir, verbose=options.verbose)

    if not venv.package_metadata:
        return _uninject_failure(
            venv.name,
            None,
            unwrapped(
                f"""
                Can't uninject from Virtual Environment {venv_dir.name!r}.
                {venv_dir.name!r} has no internal pipx metadata.
                pipx versions before 0.15.0.0 did not record it.
                Uninstall and install {venv_dir.name!r} manually to fix it.
                """
            ),
            stream=OutputStream.STDERR,
            wrap_indent="",
        )

    errors: Final[list[OperationError]] = []
    messages: Final[list[OutputMessage]] = []
    packages: Final[list[InjectionPackage]] = []
    for dependency in dependencies:
        result: OperationResult[InjectionData] = _uninject_dep(
            venv,
            dependency,
            local_bin_dir=options.local_bin_dir,
            local_man_dir=options.local_man_dir,
            leave_deps=options.leave_deps,
        )
        errors.extend(result.errors)
        messages.extend(result.messages)
        packages.extend(result.data.packages)

    return OperationResult(
        command=("uninject",),
        data=InjectionData(packages=tuple(packages), skipped=()),
        messages=tuple(messages),
        exit_code=EXIT_CODE_UNINJECT_ERROR if errors else EXIT_CODE_OK,
        errors=tuple(errors),
        succeeded=bool(packages),
    )


def _uninject_failure(
    environment: str,
    package: str | None,
    error: str,
    *,
    stream: OutputStream = OutputStream.LOG,
    wrap_indent: str | None = None,
) -> OperationResult[InjectionData]:
    return OperationResult(
        command=("uninject",),
        data=InjectionData(packages=(), skipped=()),
        messages=(OutputMessage(text=error, stream=stream, level=OutputLevel.ERROR, wrap_indent=wrap_indent),),
        exit_code=EXIT_CODE_UNINJECT_ERROR,
        errors=(
            OperationError(code="package_uninject_failed", message=error, environment=environment, package=package),
        ),
    )


def _uninject_dep(
    venv: Venv,
    package_name: str,
    *,
    local_bin_dir: Path,
    local_man_dir: Path,
    leave_deps: bool,
) -> OperationResult[InjectionData]:
    requested: Final[str] = canonicalize_name(package_name)
    # metadata keys an injected package by the name the installer reported, which pip leaves as declared (Mixed_Case),
    # and `inject --with-suffix` adds the environment suffix, so users spell it black@1 too
    package_name = next(
        (
            name
            for name, injected_package in venv.pipx_metadata.injected_packages.items()
            if requested in {canonicalize_name(name), canonicalize_name(f"{name}{injected_package.exposure.suffix}")}
        ),
        requested,
    )

    if canonicalize_name(package_name) == canonicalize_name(venv.main_package_name):
        return _uninject_failure(
            venv.name,
            package_name,
            unwrapped(
                f"""
                {package_name} is the main package of {venv.root.name}
                venv. Use `pipx uninstall {venv.root.name}` to uninstall instead of uninject.
                """
            ),
            wrap_indent=" " * 4,
        )

    if package_name not in venv.pipx_metadata.injected_packages:
        return _uninject_failure(
            venv.name,
            masked_name := redact_url_credentials(package_name),
            f"{masked_name} is not in the {venv.root.name} venv. Skipping.",
        )

    package: Final[PackageInfo] = venv.package_metadata[package_name]
    resource_paths: Final[set[Path]] = _get_include_resource_paths(package, venv, local_bin_dir, local_man_dir)

    required_by: Final[str | None] = _remove_injection(venv, package_name, package, leave_deps=leave_deps)

    if package.exposure.include_apps:
        expected: Final[set[Path]] = get_expected_venv_resource_paths(venv, local_bin_dir, local_man_dir)
        for path in drop_links_taken_over(resource_paths - expected, venv.root):
            try:
                safe_unlink(path)
            except FileNotFoundError:
                _LOGGER.info("tried to remove but couldn't find %s", path)
            else:
                _LOGGER.info("removed file %s", path)

    deps_string: Final[str] = "" if leave_deps or required_by else " and its dependencies"
    kept_string: Final[str] = f", but kept it installed because {BOLD(required_by)} requires it" if required_by else ""
    return OperationResult(
        command=("uninject",),
        data=InjectionData(
            packages=(
                InjectionPackage(
                    environment=venv.name,
                    package=f"{package.package}{package.exposure.suffix}",
                    version=package.package_version,
                    status=InjectionStatus.UNINJECTED,
                    location=str(venv.root),
                ),
            ),
            skipped=(),
        ),
        messages=(
            OutputMessage(
                text=(
                    f"Uninjected package {BOLD(package_name)}{deps_string} from venv {BOLD(venv.root.name)}"
                    f"{kept_string} {STARS}"
                )
            ),
        ),
    )


def _get_include_resource_paths(
    package: PackageInfo, venv: Venv, local_bin_dir: Path, local_man_dir: Path
) -> set[Path]:
    apps: Final[set[str]] = {
        name for app in package.apps_to_expose for name in exposed_app_names(app, package.exposure.suffix)
    }
    man_pages: Final[set[str]] = set(package.man_pages_to_expose)
    completions: Final[set[str]] = set(package.completions_to_expose)
    return (
        {path for path in get_package_bin_dir_app_paths(package, venv.bin_path, local_bin_dir) if path.name in apps}
        | {
            path
            for section in MAN_SECTIONS
            for path in get_package_man_paths(package, venv.man_path / section, local_man_dir / section)
            if str(Path(path.parent.name) / path.name) in man_pages
        }
        | {
            path
            for section in COMPLETION_SECTIONS
            for path in get_package_completion_paths(
                package, venv.man_path.parent / section, CTX.completion_dir / section
            )
            if f"{path.parent.parent.name}/{path.parent.name}/{path.name}" in completions
        }
    )


def _remove_injection(venv: Venv, package_name: str, package: PackageInfo, *, leave_deps: bool) -> str | None:
    distributions, env = _installed_distributions(venv.maintenance_python)
    target: Final[str] = canonicalize_name(package_name)
    roots: Final[dict[str, PackageInfo]] = venv.package_metadata
    del roots[package_name]
    required: Final[dict[str, str]] = _requested_packages(roots, distributions, env)
    orphaned: set[str] = set()
    if target in required:
        if not leave_deps and package.package_or_url and get_extras(package.package_or_url):
            injected: Final[dict[str, str]] = _requested_packages({target: package}, distributions, env)
            # For packages outside pipx's dependency trees we don't know which extras were requested.
            unmanaged: Final[set[str]] = set()
            requirements: Final[dict[str, set[str]]] = _requirements_by_name(distributions, env)
            for root in distributions.keys() - required.keys() - injected.keys():
                _collect_transitive_deps(root, requirements, unmanaged)
            orphaned = injected.keys() - required.keys() - unmanaged
        venv.pipx_metadata.injected_packages.pop(package_name)
        venv.pipx_metadata.write()
    else:
        # Once the package is gone, nothing records what it pulled in.
        if not leave_deps:
            before: Final[dict[str, set[str]]] = _requirements_by_name(distributions, env)
        venv.uninstall_packages(package_name, was_injected=True)
        if not leave_deps:
            # An uninstall can drop search path entries such as an editable install's .pth.
            after: Final[dict[str, set[str]]] = _requirements_by_name(
                *_installed_distributions(venv.maintenance_python)
            )
            orphaned = _get_orphaned_dependencies(venv, target, before, after)
    if orphaned:
        _LOGGER.info("Unused dependencies: %s", orphaned)
        venv.uninstall_packages(*sorted(orphaned))
    return required.get(target)


def _installed_distributions(venv_python: Path) -> tuple[dict[str, metadata.Distribution], dict[str, str]]:
    venv_sys_path, venv_env, _ = fetch_info_in_venv(venv_python)
    return get_distributions_by_name(venv_sys_path), venv_env


def _requested_packages(
    roots: dict[str, PackageInfo], distributions: dict[str, metadata.Distribution], env: dict[str, str]
) -> dict[str, str]:
    required_by: Final[dict[str, str]] = {}
    visited: Final[set[tuple[str, frozenset[str]]]] = set()
    for name, info in roots.items():
        root: Final[str] = canonicalize_name(name)
        extras: Final[set[str]] = get_extras(info.package_or_url) if info.package_or_url else set()
        pending: Final[list[tuple[str, frozenset[str]]]] = [(root, frozenset(extras))]
        while pending:
            current, requested = pending.pop()
            # A dependency can be reached again with different extras.
            if (current, requested) in visited or (distribution := distributions.get(current)) is None:
                continue
            visited.add((current, requested))
            required_by.setdefault(current, root)
            for requirement in get_package_dependencies(distribution, set(requested), env):
                pending.append((canonicalize_name(requirement.name), frozenset(requirement.extras)))
    return required_by


def _requirements_by_name(
    distributions: dict[str, metadata.Distribution], venv_env: dict[str, str]
) -> dict[str, set[str]]:
    return {name: get_required_dependency_names(distribution, venv_env) for name, distribution in distributions.items()}


def _collect_transitive_deps(package_name: str, requirements: dict[str, set[str]], visited: set[str]) -> None:
    if package_name in visited:
        return
    visited.add(package_name)
    for dependency_name in requirements.get(package_name, set()):
        _collect_transitive_deps(dependency_name, requirements, visited)


def _get_orphaned_dependencies(
    venv: Venv, excluded_package: str, requirements_before: dict[str, set[str]], requirements_after: dict[str, set[str]]
) -> set[str]:
    pulled_in: Final[set[str]] = set()
    _collect_transitive_deps(excluded_package, requirements_before, pulled_in)
    # everything the package did not pull in stays, along with what it needs; the environment's own packages stay even
    # when the removed package was the one requiring them
    roots: Final[set[str]] = (requirements_after.keys() - pulled_in) | {
        canonicalize_name(name)
        for name in (venv.pipx_metadata.main_package.package, *venv.pipx_metadata.injected_packages)
        if name is not None
    }
    kept: Final[set[str]] = set()
    for root in roots:
        _collect_transitive_deps(root, requirements_after, kept)
    # walking reachability rather than counting dependents also frees dependencies that require each other
    return (pulled_in & requirements_after.keys()) - kept


__all__ = [
    "uninject",
]
