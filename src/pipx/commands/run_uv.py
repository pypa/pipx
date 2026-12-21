from __future__ import annotations

from pipx.emojis import HAZARD

__lazy_modules__ = [
    "contextlib",
    "packaging.requirements",
    "packaging.utils",
    "packaging.version",
    "pathlib",
    "pipx.backends.uv",
    "pipx.package_specifier",
    "pipx.paths",
    "pipx.redact",
    "pipx.subprocess_runner",
    "pipx.util",
    "pipx.wrap",
    "shutil",
    "urllib.parse",
]

import logging
import os
import sys
import urllib.parse
from contextlib import suppress
from pathlib import Path
from shutil import which
from types import MappingProxyType
from typing import TYPE_CHECKING, Final, NoReturn

from packaging.requirements import InvalidRequirement, Requirement
from packaging.utils import InvalidName, canonicalize_name
from packaging.version import InvalidVersion, Version

from pipx.backends.uv import PIP_TO_UV_INDEX_FLAGS, UvBackend, resolve_uv_binary
from pipx.package_specifier import uses_uv_no_cache, uv_run_option_value, validate_uv_local_source
from pipx.paths import CTX
from pipx.redact import redact_url_credentials
from pipx.subprocess_runner import exec_app, run_subprocess, subprocess_post_check
from pipx.util import PipxError, cli_operand_path, get_venv_paths
from pipx.wrap import pipx_wrap

if TYPE_CHECKING:
    from collections.abc import Iterator

    from pipx.options import RunOptions

_LOGGER: Final[logging.Logger] = logging.getLogger(__name__)

_UV_FORMAT_CONTROL_FLAG_MAP: Final[MappingProxyType[str, tuple[str, str]]] = MappingProxyType({
    "--no-binary": ("--no-binary", "--no-binary-package"),
    "--only-binary": ("--no-build", "--no-build-package"),
})


_UV_BOOL_FLAG_MAP: Final[MappingProxyType[str, str]] = MappingProxyType({
    "--pre": "--prerelease=allow",
    "--no-index": "--no-index",
    "--no-cache-dir": "--no-cache",
    "--no-cache": "--no-cache",
    "-n": "--no-cache",
    "--upgrade": "--upgrade",
    "-U": "--upgrade",
})
_UV_VALUE_FLAG_MAP: Final[MappingProxyType[str, str]] = MappingProxyType({
    "--extra-index-url": "--extra-index-url",
    "--find-links": "--find-links",
    "-f": "-f",
    "--trusted-host": "--allow-insecure-host",
})


def run_via_uv_tool_run(app: str, package_or_url: str, options: RunOptions) -> NoReturn:
    """Run an app through ``uv tool run``, replacing the current process.

    :param app: the app name.
    :param package_or_url: the package spec or URL to install.
    :param options: the options of the run.
    :raises PipxError: when given venv arguments or a named reference without a supported absolute URL.
    """
    _reject_venv_args(options.venv_args)
    package_or_url = _uv_requirement(package_or_url, tool=True)
    validate_uv_local_source(package_or_url)
    dependencies: Final[list[str]] = [_uv_requirement(dependency) for dependency in options.dependencies]
    if not options.lookup.no_path_check and (existing_app_path := which(app)):
        _LOGGER.warning(
            pipx_wrap(
                f"""
                {HAZARD}  {app} is already on your PATH and installed at
                {existing_app_path}. Downloading and running anyway.
                """,
                subsequent_indent=" " * 4,
                stream=sys.stderr,
            )
        )

    cmd: list[str] = [str(resolve_uv_binary()), "tool", "run"]
    if package_or_url and package_or_url != app:
        cmd += ["--from", package_or_url]
    if options.interpreter.python:
        cmd += ["--python", options.interpreter.python]
    for dependency in dependencies:
        validate_uv_local_source(dependency)
        cmd += ["--with", dependency]
    if not options.use_cache and not uses_uv_no_cache(options.pip_args):
        cmd.append("--no-cache")
    if options.refresh:
        cmd.append("--refresh")
    if options.verbose:
        cmd.append("--verbose")
    cmd += translate_pip_args_for_uv(options.pip_args)
    cmd += UvBackend.cooldown_args(options.cooldown.days)
    # without the separator uv reads an app name that starts with a dash as one of its own options
    cmd += ["--", app, *options.app_args]
    exec_app(cmd)


def _reject_venv_args(venv_args: list[str]) -> None:
    # uv creates the venv, so accepting these options would ignore the requested behavior
    if venv_args:
        msg = (
            f"{' '.join(map(redact_url_credentials, venv_args))} is not supported by `pipx run` under the uv backend.\n"
            "Use `pipx run --backend pip` if you need it, or drop it."
        )
        raise PipxError(msg)


def _uv_requirement(spec: str, *, tool: bool = False) -> str:
    name, separator, reference = spec.partition("@")
    if not separator:
        return spec
    # uv accepts more whitespace and local path spellings than packaging.
    try:
        canonicalize_name(name.partition("[")[0].strip(), validate=True)
    except InvalidName:
        return spec
    if tool and name == name.strip() and reference == reference.strip():
        with suppress(InvalidRequirement, InvalidVersion):
            Requirement(name)
            if reference == "latest":
                return spec
            return f"{name}@{Version(reference)}"
    with suppress(ValueError):
        reference = reference.strip()
        url: Final[urllib.parse.SplitResult] = urllib.parse.urlsplit(reference)
        # uv classifies URL schemes case-sensitively before it tries a local path.
        normalized: Final[str] = f"{name.strip()} @ {url.scheme}{reference[len(url.scheme) :]}"
        if url.scheme in {"file", "git+file", "hg+file", "bzr+file", "svn+file"}:
            if (
                url.netloc.lower() in {"", "localhost"}
                and url.path.startswith("/")
                and (os.name != "nt" or Path(urllib.parse.unquote(url.path).removeprefix("/")).is_absolute())
            ):
                return normalized.replace(f"://{url.netloc}", "://localhost", 1) if url.netloc else normalized
        elif url.netloc and url.scheme in {
            "http",
            "https",
            "git+http",
            "git+https",
            "git+ssh",
            "git+git",
            "hg+http",
            "hg+https",
            "hg+ssh",
            "hg+static-http",
            "bzr+http",
            "bzr+https",
            "bzr+ssh",
            "bzr+sftp",
            "bzr+ftp",
            "bzr+lp",
            "svn+http",
            "svn+https",
            "svn+ssh",
            "svn+svn",
        }:
            return normalized
    msg = f"Expected an absolute URL in {redact_url_credentials(spec)!r}."
    raise PipxError(msg)


def translate_pip_args_for_uv(pip_args: list[str]) -> list[str]:
    """Translate pip install arguments into their uv equivalents.

    :param pip_args: the pip arguments to translate.
    :returns: the uv arguments.
    :raises PipxError: when an argument has no uv equivalent, such as ``--editable``.
    """
    return _translate_pip_args(pip_args, pip_install=False)


def _translate_pip_args(pip_args: list[str], *, pip_install: bool) -> list[str]:
    format_control: Final[dict[str, set[str]]] = {flag: set() for flag in _UV_FORMAT_CONTROL_FLAG_MAP}
    translated: Final[list[str]] = []
    iterator: Final[Iterator[str]] = iter(pip_args)
    for arg in iterator:
        _translate_one_pip_arg(arg, iterator, translated, format_control)
    for flag, packages in format_control.items():
        all_flag, package_flag = _UV_FORMAT_CONTROL_FLAG_MAP[flag]
        if pip_install and packages:
            translated.extend((flag, ":all:" if ":all:" in packages else ",".join(sorted(packages))))
        elif ":all:" in packages:
            translated.append(all_flag)
        else:
            for package in sorted(packages):
                translated.extend((package_flag, package))
    return translated


def _translate_one_pip_arg(
    arg: str,
    iterator: Iterator[str],
    translated: list[str],
    format_control: dict[str, set[str]],
) -> None:
    if arg in {"-q", "-qq", "--quiet"}:
        return
    if arg in {"--editable", "-e"}:
        msg = (
            "`--editable` is not supported by `pipx run --backend uv`.\n"
            "Use `pipx run --backend pip` for editable installs."
        )
        raise PipxError(msg)
    if (translated_bool := _UV_BOOL_FLAG_MAP.get(arg)) is not None:
        translated.append(translated_bool)
        return
    flag, separator, attached_value = arg.partition("=")
    if flag in _UV_FORMAT_CONTROL_FLAG_MAP:
        value = attached_value if separator else _next_pip_arg(flag, iterator)
        other_flag = "--only-binary" if flag == "--no-binary" else "--no-binary"
        _update_format_control(flag, value, format_control[flag], format_control[other_flag])
        return
    if (translated_flag := PIP_TO_UV_INDEX_FLAGS.get(flag) or _UV_VALUE_FLAG_MAP.get(flag)) is not None:
        value = uv_run_option_value(
            flag, attached_value if separator else next(iterator, None), Path.cwd(), attached=bool(separator)
        )
        if separator:
            translated.append(f"{translated_flag}={value}")
        else:
            translated.extend([translated_flag, value])
        return
    msg = (
        f"--pip-args contains {redact_url_credentials(arg)!r}, which has no `uv tool run` equivalent.\n"
        "Use `--backend pip` if you need pip-only flags."
    )
    raise PipxError(msg)


def _next_pip_arg(flag: str, iterator: Iterator[str]) -> str:
    try:
        return next(iterator)
    except StopIteration as exc:
        msg = f"Missing value for {flag!r} in --pip-args."
        raise PipxError(msg) from exc


def _update_format_control(flag: str, value: str, target: set[str], other: set[str]) -> None:
    try:
        packages = [
            package if package in {":all:", ":none:"} else canonicalize_name(package, validate=True)
            for package in value.split(",")
        ]
    except InvalidName:
        msg = f"Invalid value for {flag!r} in --pip-args: {redact_url_credentials(value)!r}."
        raise PipxError(msg) from None
    # The last :all: erases everything before it, including the opposite restriction.
    if (last_all := max((index for index, package in enumerate(packages) if package == ":all:"), default=-1)) >= 0:
        target.clear()
        other.clear()
        target.add(":all:")
        packages = packages[last_all + 1 :]
        if ":none:" not in packages:
            return
    for package in packages:
        if package == ":none:":
            target.clear()
        else:
            other.discard(package)
            target.add(package)


def run_script_via_uv_run(
    script_path: Path, venv_dir: Path, options: RunOptions, *, script_dependencies: list[str] | None
) -> NoReturn:
    """Use uv's script environment and pass any interpreter arguments to its Python.

    :param script_path: the script to run, whose inline metadata may declare its requirements.
    :param venv_dir: the script environment for uv to activate.
    :param options: the options of the run.
    :param script_dependencies: the requirements declared by the script.
    :raises PipxError: when given venv arguments or a named reference without a supported absolute URL.
    """
    _reject_venv_args(options.venv_args)
    for requirement in script_dependencies or ():
        validate_uv_local_source(requirement)
    dependencies: Final[list[str]] = [_uv_requirement(dependency) for dependency in options.dependencies]
    # uv searches for project config from --project, or else from the script's directory, which another account may own
    python_args: Final[list[str]] = options.interpreter.python_args
    cmd: list[str] = [str(resolve_uv_binary()), "sync" if python_args else "run", "--active"]
    if not python_args:
        cmd.append("--script")
    cmd += ["--project", str(CTX.home)]
    if options.interpreter.python:
        cmd += ["--python", options.interpreter.python]
    if not options.use_cache and not uses_uv_no_cache(options.pip_args):
        cmd.append("--no-cache")
    if options.refresh:
        cmd.append("--refresh")
    if options.verbose:
        cmd.append("--verbose")
    for dependency in dependencies:
        validate_uv_local_source(dependency)
        cmd += ["--with", dependency]
    cmd += translate_pip_args_for_uv(options.pip_args)
    cmd += UvBackend.cooldown_args(options.cooldown.days)
    env: Final[dict[str, str]] = {**os.environ, "VIRTUAL_ENV": str(venv_dir)}
    if python_args:
        subprocess_post_check(
            run_subprocess(
                [*cmd, "--script", script_path], env_overrides={"VIRTUAL_ENV": str(venv_dir)}, stream_output=True
            ),
            streamed=True,
        )
        bin_path, python, _ = get_venv_paths(venv_dir)
        env["PATH"] = os.pathsep.join((str(bin_path), os.environ.get("PATH", os.defpath)))
        exec_app([python, *python_args, cli_operand_path(script_path), *options.app_args], env=env)
    cmd += [cli_operand_path(script_path), *options.app_args]
    exec_app(cmd, env=env)


def prepare_uv_tool_fallback_args(options: RunOptions) -> list[str]:
    """Preserve native uv tool option validation when pipx manages the environment.

    :param options: the options of the run.
    :returns: the equivalent arguments for ``uv pip install``.
    :raises PipxError: when an argument is unsupported by ``uv tool run``.
    """
    _reject_venv_args(options.venv_args)
    return _translate_pip_args(options.pip_args, pip_install=True)


__all__ = [
    "prepare_uv_tool_fallback_args",
    "run_script_via_uv_run",
    "run_via_uv_tool_run",
    "translate_pip_args_for_uv",
]
