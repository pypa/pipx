from __future__ import annotations

__lazy_modules__ = [
    "email.parser",
    "hashlib",
    "json",
    "packaging",
    "packaging.pylock",
    "packaging.requirements",
    "packaging.tags",
    "packaging.utils",
    "packaging.version",
    "pathlib",
    "pipx.backends",
    "pipx.backends.uv",
    "pipx.package_specifier",
    "pipx.paths",
    "pipx.redact",
    "pipx.requires_python",
    "pipx.subprocess_runner",
    "shutil",
    "tempfile",
    "tomllib",
    "urllib.parse",
    "urllib.request",
    "zipfile",
]

import hashlib
import json
import os
import re
import shutil
import tomllib
from email.parser import BytesHeaderParser
from pathlib import Path
from tempfile import TemporaryDirectory, mkdtemp
from typing import TYPE_CHECKING, Final
from urllib.parse import unquote, urlsplit
from urllib.request import url2pathname
from zipfile import BadZipFile, ZipFile

import packaging
from packaging.pylock import Pylock, PylockValidationError
from packaging.requirements import Requirement
from packaging.tags import create_compatible_tags_selector, parse_tag
from packaging.utils import canonicalize_name, parse_wheel_filename
from packaging.version import InvalidVersion, Version

from pipx.backends import PIP
from pipx.backends.uv import UvBackend
from pipx.package_specifier import (
    _parse_pip_args,  # simplint: ignore[private-import-path]  # share pipx's option parsing with both installers
    absolute_pip_index_paths,
    extract_index_connection_options,
    installer_source_environment,
    uv_index_names,
)
from pipx.paths import CTX
from pipx.redact import has_url_credentials, redact_url_credentials
from pipx.requires_python import unsatisfied_by_interpreter
from pipx.subprocess_runner import private_installer_staging, run_subprocess, subprocess_post_check
from pipx.util import PipxError

if TYPE_CHECKING:
    from collections.abc import Sequence
    from subprocess import CompletedProcess

    from packaging.pylock import PackageWheel

    from pipx.venv import Venv


_SHA256: Final[re.Pattern[str]] = re.compile(r"[a-fA-F0-9]{64}")


def select_replay_wheel(  # ruff:ignore[too-many-parameters]  # restoring a snapshot also supplies its previous version
    venv: Venv,
    spec: str,
    pip_args: list[str],
    cooldown_days: int | None,
    directory: Path,
    *,
    preferred_version: str | None = None,
) -> str:
    """Select the wheel a named package can supply to other replayed packages.

    :param venv: the target environment.
    :param spec: the named requirement, including any recorded version pin.
    :param pip_args: the installer options of this package.
    :param cooldown_days: the minimum release age for this package.
    :param directory: the private directory for temporary resolver output.
    :param preferred_version: the previous version to keep if its source can still provide a compatible wheel.
    :returns: the selected wheel URL with its SHA-256.
    :raises PipxError: if the installer cannot bind the requirement to one wheel.
    """
    requirement: Final[Requirement] = Requirement(spec)
    if requirement.url is not None:
        msg = "Wheel discovery requires a named package."
        raise PipxError(msg)
    venv.validate_pip_cutoff(pip_args, cooldown_days)
    args: Final[list[str]] = [*_selection_options(pip_args), *venv.backend.cooldown_args(cooldown_days)]
    if preferred_version is not None:
        try:
            version = Version(preferred_version)
        except InvalidVersion as error:
            msg = f"Invalid recorded version for {requirement.name}."
            raise PipxError(msg) from error
        if requirement.specifier.contains(version, prereleases=True):
            preferred = Requirement(f"{canonicalize_name(requirement.name)}==={version}")
            preferred.marker = requirement.marker
            try:
                url, digest = _resolve_wheel(venv, preferred, args, directory)
            except _UnavailableWheelError:
                pass
            else:
                selected = _materialize(venv, preferred, _wheel_url(preferred, url, digest), args, directory)
                if _supports_preference(venv, str(preferred.name), selected, args, directory):
                    return selected
    url, digest = _resolve_wheel(venv, requirement, args, directory)
    return _materialize(venv, requirement, _wheel_url(requirement, url, digest), args, directory)


def _selection_options(pip_args: list[str]) -> list[str]:
    options: list[str] = []
    for argument in _parse_pip_args(pip_args):
        if extract_index_connection_options(list(argument.tokens)) or argument.name in {
            "--all-releases",
            "--cache-dir",
            "--exclude-newer",
            "--exclude-newer-package",
            "--ignore-requires-python",
            "--no-cache",
            "--no-cache-dir",
            "--no-sources",
            "--offline",
            "--only-binary",
            "--pre",
            "--prefer-binary",
            "--prerelease",
            "--refresh",
            "--resolution",
            "--system-certs",
            "--uploaded-prior-to",
        }:
            options.extend(argument.tokens)
        elif argument.name not in {
            "-q",
            "--quiet",
            "--no-compile",
            "--compile",
            "--compile-bytecode",
            "--progress-bar",
            "--no-deps",
            "--no-dependencies",
            "--force-reinstall",
            "--reinstall",
        }:
            msg = f"Cannot select a replay wheel with installer option {redact_url_credentials(argument.name)!r}."
            raise PipxError(msg)
    return options


def _resolve_wheel(venv: Venv, requirement: Requirement, args: list[str], directory: Path) -> tuple[str, str]:
    with TemporaryDirectory(dir=directory) as temporary:
        work: Final[Path] = Path(temporary)
        if isinstance(venv.backend, UvBackend):
            requirements: Final[Path] = work / "requirements.in"
            requirements.write_text(f"{requirement}\n", encoding="utf-8")
            lock: Final[Path] = work / "pylock.toml"
            process = venv.backend.compile_replay_wheel(venv.installer_python, requirements, lock, args)
            _check_resolution(process, requirement)
            try:
                with lock.open("rb") as stream:
                    (package,) = Pylock.from_dict(tomllib.load(stream)).packages
                wheel = package.archive or _target_wheel(package.wheels or (), venv.installer_python)
                return (wheel.url or (work / (wheel.path or "")).as_uri()), wheel.hashes["sha256"]
            except (OSError, ValueError, PylockValidationError, KeyError, StopIteration) as error:
                msg = f"No compatible wheel for {requirement.name} in the uv lock."
                raise PipxError(msg) from error
        report: Final[Path] = work / "report.json"
        _check_pip_profile(venv, args, downloading=False)
        process = venv.backend.install(
            venv_root=venv.root,
            venv_python=venv.installer_python,
            requirements=[str(requirement)],
            pip_args=[*args, "--dry-run", "--ignore-installed", "--only-binary=:all:", "--report", str(report)],
            no_deps=True,
            log_pip_errors=False,
            verbose=False,
        )
        _check_resolution(process, requirement)
        try:
            (candidate,) = json.loads(report.read_text(encoding="utf-8"))["install"]
            download = candidate["download_info"]
            return download["url"], download["archive_info"]["hashes"]["sha256"]
        except (OSError, ValueError, KeyError, TypeError) as error:
            msg = f"No wheel for {requirement.name} in the pip installation report."
            raise PipxError(msg) from error


def _check_resolution(process: CompletedProcess[str], requirement: Requirement) -> None:
    if not process.returncode:
        return
    if len(requirement.specifier) == 1 and (exact := next(iter(requirement.specifier))).operator == "===":
        name = canonicalize_name(requirement.name)
        pip_spec = f"{name}==={exact.version}"
        # pip ends with "No matching distribution" after index errors too. Only retry a clean resolver diagnostic.
        match (process.stderr or "").strip().splitlines():
            case [detail, summary] if summary == f"ERROR: No matching distribution found for {pip_spec}":
                unavailable = detail.startswith(
                    f"ERROR: Could not find a version that satisfies the requirement {pip_spec} (from versions: "
                )
            case [header, *_] if header.startswith("error:"):
                uv_spec = f"{name}=={exact.version}"
                # uv wraps both lines to the terminal width. Require its entire missing-version diagnostic.
                unavailable = " ".join(process.stderr.split()) == (
                    f"error: No solution found when resolving dependencies cause: Because there is no version of "
                    f"{uv_spec} and you require {uv_spec}, we can conclude that your requirements are unsatisfiable."
                )
            case [reason]:
                unavailable = reason.startswith(f"ERROR: Package '{name}' requires a different Python:")
            case _:
                unavailable = False
        if unavailable and all(
            line.startswith(("Looking in ", "Processing ", "Collecting ", "Using cached ", "INFO: pip is looking "))
            for line in (process.stdout or "").splitlines()
        ):
            msg = f"No compatible wheel for {pip_spec} at its recorded source."
            raise _UnavailableWheelError(msg)
    subprocess_post_check(process)


def _target_wheel(wheels: Sequence[PackageWheel], python: Path) -> PackageWheel:
    if len(wheels) == 1:
        return wheels[0]
    # The target may have different ABI tags from the Python running pipx.
    tags = run_subprocess([
        python,
        "-I",
        "-S",
        "-c",
        (
            "import sys; sys.path.append(sys.argv[1]); from packaging.tags import sys_tags; "
            "print(' '.join(map(str, sys_tags())))"
        ),
        str(Path(packaging.__file__).parent.parent),
    ])
    subprocess_post_check(tags)
    select = create_compatible_tags_selector(next(iter(parse_tag(tag))) for tag in tags.stdout.split())
    return next(select((entry, parse_wheel_filename(entry.filename)[-1]) for entry in wheels))


def _check_pip_profile(venv: Venv, args: list[str], *, downloading: bool) -> None:
    # Ask this pip version for its effective settings. Keep configuration values, including proxies, in the child.
    profile = run_subprocess(
        [
            venv.installer_python,
            "-I",
            "-c",
            """\
import sys
from pip._internal.commands import create_command

def settings(command):
    return vars(create_command(command, isolated=sys.argv[1] == "isolated").parse_args([])[0])

install = settings("install")
core = {"index_url", "extra_index_urls", "no_index", "trusted_hosts", "cert", "client_cert", "proxy", "cache_dir",
        "requirements", "constraints"}
if not core.issubset(install):
    sys.exit(1)
operands = ("requirements", "constraints", "dependency_groups", "requirements_from_scripts", "python")
if any(install.get(key) for key in operands):
    sys.exit(1)
if sys.argv[2] == "download":
    download = settings("download")
    if not core.issubset(download):
        sys.exit(1)
    policy = (install.keys() & download.keys()) - {"quiet", "verbose", "progress_bar", "no_color"}
    sys.exit(any(download.get(key) for key in operands) or any(install[key] != download[key] for key in policy))
""",
            "isolated" if "--isolated" in args else "configured",
            "download" if downloading else "install",
        ],
        run_dir=str(CTX.home),
        env_overrides=installer_source_environment(PIP),
        log_stdout=False,
        log_stderr=False,
    )
    if profile.returncode:
        msg = "Cannot stage a wheel with these pip install and download settings. Supply a local wheel."
        raise PipxError(msg)


class _UnavailableWheelError(PipxError):
    pass


def _materialize(venv: Venv, requirement: Requirement, url: str, args: list[str], directory: Path) -> str:
    location = urlsplit(url)
    if location.scheme != "file" and isinstance(venv.backend, UvBackend):
        # uv's cache stores unpacked wheels. A public, digest-bound URL can stay under the same native transport.
        if location.scheme in {"https", "http"} and not location.query and not has_url_credentials(url):
            return url
        msg = (
            f"Cannot stage the remote uv wheel for {requirement.name}. Supply a local wheel to replay this environment."
        )
        raise PipxError(msg)
    filename: Final[str] = unquote(location.path.rsplit("/", 1)[-1])
    if Path(filename).name != filename:
        msg = f"Invalid wheel filename for {requirement.name}."
        raise PipxError(msg)
    staging: Final[Path] = Path(mkdtemp(prefix="wheel-", dir=directory))
    wheel: Final[Path] = staging / filename
    if location.scheme != "file":
        _check_pip_profile(venv, args, downloading=True)
        with private_installer_staging(staging):
            process = venv.backend.run_raw_pip(
                venv_root=venv.root,
                venv_python=venv.installer_python,
                verbose=False,
                args=[
                    "download",
                    *absolute_pip_index_paths(args, venv.root),
                    "--dest",
                    str(staging),
                    "--only-binary=:all:",
                    "--no-deps",
                    f"{requirement.name} @ {url}",
                ],
            )
        subprocess_post_check(process)
    try:
        if location.scheme == "file":
            path = (
                location.path if location.netloc.lower() in {"", "localhost"} else f"//{location.netloc}{location.path}"
            )
            shutil.copyfile(url2pathname(path), wheel)
        with wheel.open("rb") as stream:
            digest = hashlib.file_digest(stream, "sha256").hexdigest()
    except OSError as error:
        msg = f"Cannot stage the selected wheel for {requirement.name}."
        raise PipxError(msg) from error
    if location.fragment and location.fragment.lower() != f"sha256={digest}":
        msg = f"The staged wheel for {requirement.name} differs from the selected SHA-256."
        raise PipxError(msg)
    return f"{wheel.as_uri()}#sha256={digest}"


def _wheel_url(requirement: Requirement, url: str, digest: str) -> str:
    try:
        location = urlsplit(url)
        name, version, _, _ = parse_wheel_filename(unquote(location.path.rsplit("/", 1)[-1]))
        digest_valid = _SHA256.fullmatch(digest)
    except (TypeError, ValueError) as error:
        msg = f"Invalid wheel in the resolver output for {requirement.name}."
        raise PipxError(msg) from error
    if name != canonicalize_name(requirement.name) or not requirement.specifier.contains(version, prereleases=True):
        msg = f"The selected wheel does not satisfy {requirement}."
        raise PipxError(msg)
    if not digest_valid or location.scheme not in {"file", "http", "https"} or any(char.isspace() for char in url):
        msg = f"The resolver did not supply a wheel URL and SHA-256 for {requirement.name}."
        raise PipxError(msg)
    return location._replace(fragment=f"sha256={digest}").geturl()


def _supports_preference(venv: Venv, name: str, url: str, args: list[str], directory: Path) -> bool:
    # --no-deps (uv) or --ignore-requires-python (pip) can skip the wheel's own interpreter constraint.
    location = urlsplit(url)
    with TemporaryDirectory(dir=directory) as target:
        if location.scheme == "file":
            path = Path(url2pathname(location.path))
        else:
            process = venv.backend.install(
                venv_root=venv.root,
                venv_python=venv.installer_python,
                requirements=[f"{name} @ {url}"],
                pip_args=[*args, "--target", target, "--only-binary=:all:"],
                no_deps=True,
                log_pip_errors=False,
                verbose=False,
            )
            subprocess_post_check(process)
            path = Path(target)
        try:
            if path.is_dir():
                (payload,) = (entry.read_bytes() for entry in path.glob("*.dist-info/METADATA"))
            else:
                # importlib.metadata caches ZIP readers, keeping staged wheels locked on Windows after selection.
                with ZipFile(path) as wheel:
                    (payload,) = (
                        wheel.read(entry)
                        for entry in wheel.namelist()
                        if entry.count("/") == 1 and entry.endswith(".dist-info/METADATA")
                    )
        except (OSError, BadZipFile, ValueError) as error:
            msg = "The selected wheel has no unique distribution metadata."
            raise PipxError(msg) from error
    requires = BytesHeaderParser().parsebytes(payload).get("Requires-Python")
    return not requires or unsatisfied_by_interpreter(str(requires), str(venv.installer_python)) is None


def materialize_replay_wheel(venv: Venv, name: str, url: str, pip_args: list[str], directory: Path) -> str:
    """Keep a direct wheel usable without passing its transport settings to other packages.

    :param venv: the target environment.
    :param name: the distribution the wheel must provide.
    :param url: an absolute wheel URL, optionally with a SHA-256.
    :param pip_args: the originating package's installer options.
    :param directory: the private staging directory.
    :returns: the verified wheel reference.
    :raises PipxError: when the wheel cannot be fetched with the recorded settings.
    """
    requirement: Final[Requirement] = Requirement(name)
    location = urlsplit(url)
    try:
        wheel_name, _, _, _ = parse_wheel_filename(unquote(location.path.rsplit("/", 1)[-1]))
    except ValueError as error:
        msg = f"Cannot stage a replay source that is not a wheel for {name}."
        raise PipxError(msg) from error
    if wheel_name != canonicalize_name(name) or location.scheme not in {"http", "https", "file"}:
        msg = f"The recorded wheel does not identify {name}."
        raise PipxError(msg)
    if location.fragment and not (
        _SHA256.fullmatch(location.fragment.removeprefix("sha256=")) and location.fragment.startswith("sha256=")
    ):
        msg = f"The recorded wheel for {name} needs a SHA-256 fragment or a local wheel without a fragment."
        raise PipxError(msg)
    if location.scheme == "file":
        return _materialize(venv, requirement, url, [], directory)
    args = _selection_options(pip_args)
    if isinstance(venv.backend, UvBackend) and not location.fragment:
        selected, digest = _resolve_wheel(venv, Requirement(f"{name} @ {url}"), args, directory)
        url = _wheel_url(requirement, selected, digest)
    return _materialize(venv, requirement, url, args, directory)


def check_replay_wheel_transport(url: str, source_args: list[str], consumer_args: list[str]) -> None:
    """Check that consuming a remote wheel preserves the originating transport.

    :param url: the selected wheel URL.
    :param source_args: the originating package's installer options.
    :param consumer_args: the consuming package's installer options.
    :raises PipxError: if the consumer would fetch the wheel under different settings.
    """
    if urlsplit(url).scheme == "file":
        return
    source: Final[list[tuple[str, str | None]]] = _transport_options(source_args)
    consumer: Final[list[tuple[str, str | None]]] = _transport_options(consumer_args)
    if source == consumer:
        return
    if (
        _without_public_indexes(source) == _without_public_indexes(consumer)
        and not uv_index_names(source_args)
        and not uv_index_names(consumer_args)
        and _anonymous_index_options([*source, *consumer])
        and UvBackend().uses_default_replay_settings()
    ):
        return
    msg = "Replaying this remote wheel requires matching installer transport settings. Supply a local wheel."
    raise PipxError(msg)


def _transport_options(args: list[str]) -> list[tuple[str, str | None]]:
    # Keep unknown options: they may select a workspace, proxy, cache or authentication policy.
    ignored = {
        "-q",
        "--quiet",
        "--verbose",
        "-v",
        "--no-compile",
        "--compile",
        "--compile-bytecode",
        "--progress-bar",
        "--force-reinstall",
        "--reinstall",
        "--reinstall-package",
        "--no-deps",
        "--no-dependencies",
        "-e",
        "--editable",
        "--pre",
        "--prerelease",
        "--uploaded-prior-to",
        "--exclude-newer",
        "--exclude-newer-package",
    }
    return [(arg.name, arg.value) for arg in _parse_pip_args(args) if arg.name not in ignored]


def _without_public_indexes(options: list[tuple[str, str | None]]) -> list[tuple[str, str | None]]:
    kept: list[tuple[str, str | None]] = []
    for key, value in options:
        if value and key in {"-i", "--index-url", "--default-index", "--index", "--extra-index-url"}:
            location = urlsplit(value)
            if (
                location.scheme in {"https", "http"}
                and location.hostname
                and not (
                    location.query or location.fragment or location.username is not None or has_url_credentials(value)
                )
            ):
                continue
        kept.append((key, value))
    return kept


def _anonymous_index_options(options: list[tuple[str, str | None]]) -> bool:
    if any(
        key in {"--config-file", "--project", "--directory", "--keyring-provider"}
        or (value and has_url_credentials(value))
        for key, value in options
    ):
        return False
    for key, value in os.environ.items():
        if key in {
            "UV_KEYRING_PROVIDER",
            "UV_CREDENTIALS_DIR",
            "UV_CONFIG_FILE",
            "UV_WORKING_DIR",
            "UV_WORKING_DIRECTORY",
        }:
            return False
        if key.startswith("UV_INDEX_") and key.endswith(("_USERNAME", "_PASSWORD", "_TOKEN")):
            return False
        if key in {
            "UV_INDEX",
            "UV_INDEX_URL",
            "UV_DEFAULT_INDEX",
            "UV_EXTRA_INDEX_URL",
            "PIP_INDEX_URL",
            "PIP_EXTRA_INDEX_URL",
        } and has_url_credentials(value):
            return False
    return True


__all__ = [
    "check_replay_wheel_transport",
    "materialize_replay_wheel",
    "select_replay_wheel",
]
