from __future__ import annotations

from pipx.emojis import HAZARD

__lazy_modules__ = [
    "itertools",
    "packaging.specifiers",
    "packaging.utils",
    "pathlib",
    "pipx.redact",
    "pipx.util",
    "pipx.wrap",
    "shlex",
    "tomllib",
    "urllib.parse",
]

import errno
import logging
import os
import re
import shlex
import stat
import sys
import tomllib
import urllib.parse
from dataclasses import dataclass, replace
from itertools import chain, takewhile
from pathlib import Path
from types import MappingProxyType
from typing import TYPE_CHECKING, Final, TypeAlias

from functools import cache, partial  # isort: skip

from packaging.specifiers import SpecifierSet
from packaging.utils import InvalidName, InvalidWheelFilename, canonicalize_name, parse_wheel_filename

from pipx.backends import PIP, UV
from pipx.redact import redact_url_credentials
from pipx.util import PipxError, cli_operand_path
from pipx.wrap import pipx_wrap

if TYPE_CHECKING:
    from collections.abc import Iterable, Iterator
    from email.header import Header

    from packaging.requirements import Requirement

    from pipx.result import JsonValue

_LOGGER: Final[logging.Logger] = logging.getLogger(__name__)
_INDEX_NAME: Final[re.Pattern[str]] = re.compile(r"[A-Za-z0-9._-]+")
_NSSWITCH_ENTRY: Final[re.Pattern[str]] = re.compile(
    r"""
    \s*                      # leading blanks
    (?P<database>[^\s:]+)    # database name, which glibc ends at the first blank or colon
    [\s:]                    # the one separator glibc consumes
    (?P<services>.*)         # sources and actions
    """,
    re.VERBOSE,
)
_LOCAL_FILE_URL_PREFIX: Final[re.Pattern[str]] = re.compile(
    r"""
    file:                      # local file scheme
    (?://(?:localhost)?)?      # optional empty or localhost authority
    / (?!/)                    # absolute path, without a UNC share prefix
    """,
    re.VERBOSE,
)
_REQUIREMENT_PREFIX: Final[re.Pattern[str]] = re.compile(
    r"""
    ^\s* [A-Za-z0-9] [A-Za-z0-9._-]* \s*  # project name
    (?: [!<>=~;@(]                         # version, marker or direct reference
      | \[ (?: [^/\\]* $                  # extras on a bare operand
             | [^\]/\\]* \] \s* [!<>=~;@(] # extras followed by requirement syntax
           )
    )
    """,
    re.VERBOSE,
)
_METADATA_PATH: Final[re.Pattern[str]] = re.compile(r"[^/]+\.dist-info/METADATA")
_TRAILING_EXTRAS: Final[re.Pattern[str]] = re.compile(
    r"""
    (?P<path>.+)                # the path
    (?P<extras>\[[^\[\]]+\])  # one trailing [extras] group
    $
    """,
    re.VERBOSE,
)

_PIP_LONG_FLAGS: Final[frozenset[str]] = frozenset({
    "--break-system-packages",
    "--check-build-dependencies",
    "--compile",
    "--debug",
    "--disable-pip-version-check",
    "--dry-run",
    "--force-reinstall",
    "--help",
    "--ignore-installed",
    "--ignore-requires-python",
    "--isolated",
    "--no-build-isolation",
    "--no-cache-dir",
    "--no-clean",
    "--no-color",
    "--no-compile",
    "--no-dependencies",
    "--no-deps",
    "--no-index",
    "--no-input",
    "--no-proxy-env",
    "--no-python-version-warning",
    "--no-require-hashes",
    "--no-user",
    "--no-warn-conflicts",
    "--no-warn-script-location",
    "--only-dependencies",
    "--only-deps",
    "--pre",
    "--prefer-binary",
    "--quiet",
    "--require-hashes",
    "--require-venv",
    "--require-virtualenv",
    "--upgrade",
    "--use-pep517",
    "--user",
    "--verbose",
    "--version",
})
# uv pip install's own flags, recorded for a uv environment
_LONG_FLAGS: Final[frozenset[str]] = _PIP_LONG_FLAGS | {
    "--all-extras",
    "--check",
    "--compile-bytecode",
    "--exact",
    "--managed-python",
    "--no-break-system-packages",
    "--no-build",
    "--no-cache",
    "--no-config",
    "--no-editable",
    "--no-managed-python",
    "--no-progress",
    "--no-python-downloads",
    "--no-sources",
    "--no-verify-hashes",
    "--offline",
    "--refresh",
    "--reinstall",
    "--require-build-hashes",
    "--strict",
    "--system",
    "--system-certs",
}
# pip install's long options taking a value, from pip's cli/cmdoptions.py and commands/install.py
_PIP_VALUE_OPTIONS: Final[frozenset[str]] = frozenset({
    "--abi",
    "--all-releases",
    "--build-constraint",
    "--cache-dir",
    "--cert",
    "--client-cert",
    "--config-settings",
    "--constraint",
    "--default-timeout",
    "--editable",
    "--exists-action",
    "--extra-index-url",
    "--find-links",
    "--group",
    "--implementation",
    "--index-url",
    "--keyring-provider",
    "--local-log",
    "--log",
    "--log-file",
    "--no-binary",
    "--only-binary",
    "--only-final",
    "--platform",
    "--prefix",
    "--progress-bar",
    "--proxy",
    "--pypi-url",
    "--python",
    "--python-version",
    "--refresh-package",
    "--report",
    "--requirement",
    "--requirements-from-script",
    "--resume-retries",
    "--retries",
    "--root",
    "--root-user-action",
    "--source",
    "--source-dir",
    "--source-directory",
    "--src",
    "--target",
    "--timeout",
    "--trusted-host",
    "--upgrade-strategy",
    "--uploaded-prior-to",
    "--use-deprecated",
    "--use-feature",
})
# a later upgrade or reinstall replays what pipx records, possibly as root, so a one-shot input or an output location
# recorded here would be read or written again after its directory has changed hands
_PIP_DESTINATION_OPTIONS: Final[frozenset[str]] = frozenset({"-t", "--target", "--root", "--prefix", "--user"})
_PIP_ONE_SHOT_OPTIONS: Final[frozenset[str]] = frozenset({
    "-r",
    "--requirement",
    "--requirements",
    "--requirements-from-script",
    "--group",
    *_PIP_DESTINATION_OPTIONS,
    "--src",
    "--source",
    "--source-dir",
    "--source-directory",
    "--report",
    "--log",
    "--log-file",
    "--local-log",
    "--cache-dir",
})
_PIP_LONG_EDITABLE_OPTIONS: Final[frozenset[str]] = frozenset({"--editable"})
_PIP_EDITABLE_OPTIONS: Final[frozenset[str]] = _PIP_LONG_EDITABLE_OPTIONS | {"-e"}
# recorded options naming what to install from, what to trust or where uv reads its configuration, by file or
# directory
_PIP_SOURCE_PATH_OPTIONS: Final[frozenset[str]] = frozenset({
    "-b",
    "-c",
    "-f",
    "--build-constraint",
    "--build-constraints",
    "--cert",
    "--client-cert",
    "--config-file",
    "--constraint",
    "--constraints",
    "--directory",
    "--exclude",
    "--excludes",
    "--find-links",
    "--override",
    "--overrides",
    "--project",
})
# --group accepts a group name, optionally preceded by a pyproject.toml path
_PIP_PATH_OPTIONS: Final[frozenset[str]] = (_PIP_ONE_SHOT_OPTIONS | _PIP_SOURCE_PATH_OPTIONS) - {"--group", "--user"}
_UV_CONFIG_OPTIONS: Final[frozenset[str]] = frozenset({"--config-file", "--directory", "--no-config", "--project"})
_UPLOAD_CUTOFF_OPTIONS: Final[frozenset[str]] = frozenset({
    "--uploaded-prior-to",
    "--exclude-newer",
    "--exclude-newer-package",
})
# value-taking options a recorded snapshot may carry, as their (uv, pip) spellings
_VALUE_OPTION_SPELLINGS: Final[MappingProxyType[str, tuple[str, str]]] = MappingProxyType({
    **dict.fromkeys(("--default-index", "--index-url", "--pypi-url", "-i"), ("--default-index", "--index-url")),
    **dict.fromkeys(("--index", "--extra-index-url"), ("--index", "--extra-index-url")),
    **dict.fromkeys(("--find-links", "-f"), ("--find-links", "--find-links")),
    **dict.fromkeys(("--constraints", "--constraint", "-c"), ("--constraints", "--constraint")),
    **dict.fromkeys(("--allow-insecure-host", "--trusted-host"), ("--allow-insecure-host", "--trusted-host")),
    **{
        option: (option, option)
        for option in (_UV_CONFIG_OPTIONS - {"--no-config"})
        | _UPLOAD_CUTOFF_OPTIONS
        | {"--keyring-provider", "--index-strategy", "--prerelease"}
    },
})
_NO_CACHE_SPELLINGS: Final[MappingProxyType[str, tuple[str, str]]] = MappingProxyType(
    dict.fromkeys(("--no-cache", "--no-cache-dir", "-n"), ("--no-cache", "--no-cache-dir"))
)


def parse_specifier_for_install(package_spec: str, pip_args: list[str]) -> tuple[str, list[str]]:
    """Split a package spec into the package or URL to install and the pip arguments.

    Drops ``--editable`` with a warning when the spec is not a local path.

    :param package_spec: the package spec, a name, a path, a URL or a requirement.
    :param pip_args: the pip arguments of the install.
    :returns: the package or URL to install, and the pip arguments.
    """
    parsed_package: Final[_ParsedPackage] = _parse_specifier(package_spec)
    package_or_url: Final[str] = _parsed_package_to_package_or_url(parsed_package, remove_version_specifiers=False)
    arguments, operands = _parse_install_args(pip_args)
    if not isinstance(parsed_package, _LocalPath):
        filtered: Final[list[_PipArgument]] = [
            argument for argument in arguments if not _is_implicit_editable(argument)
        ]
        if len(filtered) != len(arguments):
            _LOGGER.warning(
                pipx_wrap(
                    f"""
                    {HAZARD}  Ignoring --editable install option. pipx disallows it
                    for anything but a local path, to avoid having to create a new
                    src/ directory.
                    """,
                    subsequent_indent=" " * 4,
                    stream=sys.stderr,
                )
            )
            arguments = filtered

    return package_or_url, [
        *_render(_absolute_paths(arguments, Path.cwd())),
        *operands,
    ]


def _parse_specifier(package_spec: str, *, base: Path | None = None) -> _ParsedPackage:
    _reject_blank(package_spec)
    # match pip's PyPI precedence by checking local paths only for names that PyPI rejects
    if (valid_pep508 := _requirement(package_spec)) is not None:
        if not _is_archive_name(valid_pep508.name):
            valid_pep508.url = _absolute_direct_reference(valid_pep508.url, base)
            return _Pep508(requirement=valid_pep508)
        if not (package_path := _specifier_path(valid_pep508.name, base)).exists():
            msg = f"{package_path} does not exist"
            raise PipxError(msg)
        if valid_pep508.specifier or valid_pep508.url or valid_pep508.marker:
            msg = f"Only extras can follow the local archive {package_path}"
            raise PipxError(msg)
        # keep the extras as typed so the bare and ./ spellings store the same spec
        return _LocalPath(path=f"{package_path.resolve()}{split_path_extras(package_spec.strip())[1]}")

    try:
        parsed_url: Final[urllib.parse.SplitResult] = urllib.parse.urlsplit(package_spec)
    except ValueError:
        msg = f"Unable to parse package spec: {redact_url_credentials(package_spec)}"
        raise PipxError(msg) from None
    if parsed_url.scheme and (
        parsed_url.netloc or (parsed_url.scheme in {"file", "git+file", "hg+file"} and parsed_url.path.startswith("/"))
    ):
        return _Url(url=package_spec)

    if (parsed_url.scheme and not Path(package_spec).drive) or looks_like_requirement(package_spec):
        msg = f"Unable to parse package spec: {redact_url_credentials(package_spec)}"
        raise PipxError(msg)

    return _parse_local_path(package_spec, base)


def _reject_blank(package_spec: str) -> None:
    # Path("") is the working directory, so an empty spec would install whatever project it holds
    if not package_spec.strip():
        msg = f"Unable to parse package spec: {package_spec!r}"
        raise PipxError(msg)


def _requirement(package_spec: str) -> Requirement | None:
    from packaging.requirements import (  # ruff:ignore[import-outside-top-level]  # parser slows startup
        InvalidRequirement,
        Requirement,
    )

    try:
        return Requirement(package_spec)
    except InvalidRequirement:
        return None


def _is_archive_name(name: str) -> bool:
    # same extensions and case folding as pip's is_archive_file (pip._internal.utils.filetypes)
    return name.lower().endswith((
        ".whl",
        ".zip",
        ".tar.bz2",
        ".tbz",
        ".tar.gz",
        ".tgz",
        ".tar",
        ".tar.xz",
        ".txz",
        ".tlz",
        ".tar.lz",
        ".tar.lzma",
    ))


def _absolute_direct_reference(source: str | None, base: Path | None) -> str | None:
    if source is None:
        return None
    try:
        url: Final[urllib.parse.SplitResult] = urllib.parse.urlsplit(source)
    except ValueError:
        msg = f"Unable to parse package spec: {redact_url_credentials(source)}"
        raise PipxError(msg) from None
    drive: Final[str] = os.path.splitdrive(source)[0] if url.scheme else ""
    if drive and Path(source).is_absolute():
        return source
    if not drive and (url.netloc or (url.scheme and (url.scheme != "file" or url.path.startswith("/")))):
        return source
    if not url.path:
        msg = "A local direct reference must name a file or directory."
        raise PipxError(msg)
    absolute: Final[str] = (
        _specifier_path(drive + os.fsdecode(urllib.parse.unquote_to_bytes(url.path)), base).resolve().as_uri()
    )
    return urllib.parse.urlsplit(absolute)._replace(query=url.query, fragment=url.fragment).geturl()


def _specifier_path(package_spec: str, base: Path | None) -> Path:
    path: Final[Path] = Path(package_spec).expanduser()
    return path if base is None else base / path


def split_path_extras(package_spec: str) -> tuple[str, str]:
    """Split valid extras from the end of a local path regardless of its directory entries.

    :param package_spec: a path with optional extras.
    :returns: the path and the original bracketed extras, if present.
    """
    if (match := _TRAILING_EXTRAS.fullmatch(package_spec)) and _requirement(f"project{match['extras']}") is not None:
        return match["path"], match["extras"]
    return package_spec, ""


def looks_like_requirement(value: str) -> bool:
    """Return whether an operand starts with a distribution name and requirement syntax.

    :param value: the operand as entered on the command line.
    :returns: whether local file discovery must leave the operand to the requirement parser.
    """
    return _REQUIREMENT_PREFIX.match(value) is not None


def _parse_local_path(package_spec: str, base: Path | None) -> _LocalPath:
    package_path_str, package_extras_str = split_path_extras(package_spec)
    if (package_path := _specifier_path(package_path_str, base)).exists():
        from pipx.script import local_script  # ruff:ignore[import-outside-top-level]  # only local file specs can use a script alias

        if local_script(package_path_str if base is None else str(package_path)) is not None:
            return _LocalPath(path=f"{package_path.absolute()}{package_extras_str}")
        resolved: Final[Path] = package_path.resolve()
        # A trailing separator keeps a literal bracketed directory name distinct from extras on replay.
        separator: Final[str] = os.sep if split_path_extras(str(resolved))[1] and resolved.is_dir() else ""
        return _LocalPath(path=f"{resolved}{separator}{package_extras_str}")

    if "/" in package_path_str or os.sep in package_path_str or Path(package_path_str).drive:
        msg = f"{redact_url_credentials(package_path_str)} does not exist"
        raise PipxError(msg)
    msg = f"Unable to parse package spec: {redact_url_credentials(package_spec)}"
    raise PipxError(msg)


def _parsed_package_to_package_or_url(parsed_package: _ParsedPackage, *, remove_version_specifiers: bool) -> str:
    match parsed_package:
        case _Pep508(requirement=requirement):
            if requirement.marker is not None:
                _LOGGER.warning(
                    pipx_wrap(
                        f"""
                        {HAZARD}  Ignoring environment markers
                        ({requirement.marker}) in package
                        specification. Use pipx options to specify this type of
                        information.
                        """,
                        subsequent_indent=" " * 4,
                        stream=sys.stderr,
                    )
                )
            package_or_url = _package_or_url_from_pep508(
                requirement, remove_version_specifiers=remove_version_specifiers
            )
        case _Url(url=url):
            package_or_url = url
        case _LocalPath(path=path):
            package_or_url = path

    _LOGGER.info("cleaned package spec: %s", redact_url_credentials(package_or_url))
    return package_or_url


def _package_or_url_from_pep508(requirement: Requirement, *, remove_version_specifiers: bool = False) -> str:
    requirement.marker = None
    requirement.name = canonicalize_name(requirement.name)
    if remove_version_specifiers:
        requirement.specifier = SpecifierSet("")
    return str(requirement)


def _parse_install_args(
    pip_args: list[str], *, split_short_equals: bool = True
) -> tuple[list[_PipArgument], list[str]]:
    parsed: Final[list[_PipArgument]] = _PARSE_ARGS_WITH_OPERANDS(pip_args, split_short_equals=split_short_equals)
    for index, argument in enumerate(parsed):
        if argument.name == "--":
            return parsed[:index], [operand.name for operand in parsed[index:]]
    return parsed, []


def _is_implicit_editable(argument: _PipArgument) -> bool:
    if argument.name != "--editable" or argument.separator is not None:
        return False
    value: Final[str | None] = argument.value
    return value is None or (
        value.startswith("--") and Path(value).name == value and not Path(split_path_extras(value)[0]).is_dir()
    )


def _render(  # simplint: ignore[definition-before-use]  # keep path normalization in place for #2666
    arguments: Iterable[_PipArgument],
) -> list[str]:
    return [token for argument in arguments for token in argument.tokens]


def _absolute_paths(  # simplint: ignore[definition-before-use]  # shared index path normalization
    arguments: list[_PipArgument],
    base: Path,
    *,
    recorded: bool = False,
    uv_find_links: bool = False,
    uv_run: bool = False,
) -> list[_PipArgument]:
    if not recorded:
        _reject_empty_paths(arguments)

    def absolute_indexes(option: str, value: str) -> str:
        if option == "--index":
            # uv splits the value on whitespace, so local indexes are written as file URIs.
            return " ".join(
                _absolute_index(location, base, named=True, follow_links=not recorded) for location in value.split()
            )
        return _absolute_index(value, base, named=option == "--default-index", follow_links=not recorded)

    # Keep an empty recorded value readable without turning it into the environment directory.
    return [
        replace(
            argument,
            value=uv_run_option_value(argument.name, argument.value, base, attached=argument.separator is not None),
        )
        if uv_run
        and argument.name in {"-f", "-i", "--index-url", "--extra-index-url", "--find-links", "--trusted-host"}
        else replace(
            argument,
            value=(
                _absolute_uv_find_links(argument.value, base)
                if uv_find_links and argument.name in {"-f", "--find-links"}
                else _absolute_path_value(argument.value, base, follow_links=not recorded)
            ),
        )
        if argument.name in _PIP_PATH_OPTIONS and argument.value is not None and argument.value.strip()
        else replace(argument, value=absolute_indexes(argument.name, argument.value))
        if argument.name in {"--index", "--default-index", "--index-url", "--pypi-url", "--extra-index-url", "-i"}
        and argument.value is not None
        else argument
        for argument in arguments
    ]


def _reject_empty_paths(arguments: list[_PipArgument]) -> None:
    for argument in arguments:
        if argument.name in _PIP_PATH_OPTIONS and argument.value is not None and not argument.value.strip():
            msg = f"{argument.name} is empty. Pass a path or leave the option out."
            raise PipxError(msg)


def _absolute_index(value: str, base: Path, *, named: bool, follow_links: bool = True) -> str:
    name, separator, location = value.partition("=")
    prefix: Final[str] = f"{name}=" if named and separator and _INDEX_NAME.fullmatch(name) else ""
    if not prefix:
        location = value
    # Bare names can select an index defined in uv configuration.
    if not location or (named and not prefix and location not in {".", ".."} and _INDEX_NAME.fullmatch(location)):
        return value
    path: Final[Path] = Path(_absolute_path_value(location, base, follow_links=follow_links))
    return prefix + path.as_uri() if path.is_absolute() else value


def uv_run_option_value(flag: str, value: str | None, base: Path, *, attached: bool) -> str:
    """Preserve one pip source or trusted host when uv would split its value.

    :param flag: the pip option.
    :param value: the single location or host supplied to pip.
    :param base: the directory local sources are relative to.
    :param attached: whether the value was part of the option token.
    :returns: the value for uv.
    :raises PipxError: when uv cannot preserve the supplied value.
    """
    if value is None or (not attached and value.startswith("-") and value != "-"):
        msg = f"Missing value for {flag!r} in --pip-args."
        raise PipxError(msg)
    if flag == "--trusted-host":
        if " " in value:
            msg = "Pass one host per --trusted-host option."
            raise PipxError(msg)
        return value
    if not value.strip():
        msg = f"{flag} is empty. Pass a source location or leave the option out."
        raise PipxError(msg)
    try:
        if flag in {"-i", "--index-url"}:
            return _absolute_index(value, base, named=True)
        url = urllib.parse.urlsplit(value)
        if Path(value).drive or not url.scheme:
            return (base / Path(value).expanduser()).resolve().as_uri()
    except ValueError:
        msg = f"Invalid URL for {flag}."
        raise PipxError(msg) from None
    except RuntimeError:
        msg = f"Cannot resolve the source path for {flag}."
        raise PipxError(msg) from None
    # uv splits a wheelhouse on commas and extra indexes on spaces. Both options take one location in pip.
    delimiter = "," if flag in {"-f", "--find-links"} else " " if flag == "--extra-index-url" else None
    if delimiter and delimiter in value:
        if url.scheme == "file" and delimiter not in url.netloc:
            return value.replace(delimiter, urllib.parse.quote(delimiter))
        msg = f"{flag} contains a URL that uv cannot accept as a single location. Use --backend pip."
        raise PipxError(msg)
    return value


def _absolute_uv_find_links(value: str, base: Path) -> str:
    locations: Final[Iterator[str]] = (_absolute_path_value(item, base) if item else "" for item in value.split(","))
    # A directory name can introduce a comma even when the original relative path had none.
    return ",".join(Path(location).as_uri() if "," in location else location for location in locations)


def _absolute_path_value(value: str, base: Path, *, follow_links: bool = True) -> str:
    try:
        scheme: Final[str] = urllib.parse.urlsplit(value).scheme
    except ValueError:
        msg = f"Unable to parse pip argument: {redact_url_credentials(value)}"
        raise PipxError(msg) from None
    # pip writes --report - to stdout
    if value == "-" or scheme:
        return value
    path = base / Path(value).expanduser()
    # Recorded aliases must retain every component until ownership is checked at replay.
    return str(path.resolve() if follow_links else path.absolute())


def absolute_path_pip_args(pip_args: list[str], base: Path, *, uv_run: bool = False) -> list[str]:
    """Make the local paths in pip arguments absolute, relative to a base directory.

    :param pip_args: the pip arguments.
    :param base: the directory that relative paths are resolved against.
    :param uv_run: preserve single pip source locations when installing dependencies for a uv run.
    :returns: the pip arguments with absolute paths.
    :raises PipxError: when a path option has an empty value.
    """
    arguments, operands = _parse_install_args(pip_args)
    return [*_render(_absolute_paths(arguments, base, uv_run=uv_run)), *operands]


def _parse_pip_args(
    pip_args: list[str], *, split_short_equals: bool = True, respect_separator: bool = False
) -> list[_PipArgument]:
    # read as pip's optparse does, so recording, replay and index handling all see the same options
    parsed: Final[list[_PipArgument]] = []
    arguments: Final[Iterator[str]] = iter(pip_args)
    for argument in arguments:
        if respect_separator and argument == "--":
            parsed.extend(_PipArgument(name=token) for token in chain((argument,), arguments))
            break
        if argument.startswith("--"):
            parsed.append(_long_option(argument, arguments))
        elif argument.startswith("-") and argument != "-":
            parsed.extend(_short_options(argument, arguments, split_short_equals=split_short_equals))
        else:
            parsed.append(_PipArgument(name=argument))
    return parsed


@dataclass(frozen=True, slots=True, kw_only=True)
class _PipArgument:
    name: str
    value: str | None = None
    # "=" or "" when the value shares the option's token, None when the value is a token of its own
    separator: str | None = None

    @property
    def tokens(self) -> list[str]:
        if self.value is None:
            return [self.name]
        if self.separator is None:
            return [self.name, self.value]
        return [f"{self.name}{self.separator}{self.value}"]


def _long_option(argument: str, arguments: Iterator[str]) -> _PipArgument:
    spelled, separator, value = argument.partition("=")
    if (name := _long_option_name(spelled)) is None:
        return _unresolved_long_option(argument, arguments)
    if separator and name in _LONG_FLAGS:
        # pip rejects a value given to a flag, so keep it as typed
        return _PipArgument(name=argument)
    if name in _LONG_FLAGS:
        return _PipArgument(name=name)
    if separator:
        return _PipArgument(name=name, value=value, separator=separator)
    return _PipArgument(name=name, value=next(arguments, None))


def _long_option_name(spelled: str) -> str | None:
    # uv's own options taking a value; uv takes no abbreviations, and its full names must not be read as one of pip's,
    # such as --index for --index-url
    uv_value_options: Final[frozenset[str]] = frozenset({
        "--allow-insecure-host",
        "--build-constraints",
        "--color",
        "--config-file",
        "--config-setting",
        "--config-settings-package",
        "--constraints",
        "--default-index",
        "--directory",
        "--exclude",
        "--exclude-newer",
        "--exclude-newer-package",
        "--excludes",
        "--extra",
        "--fork-strategy",
        "--index",
        "--index-strategy",
        "--link-mode",
        "--no-build-isolation-package",
        "--no-editable-package",
        "--no-sources-package",
        "--output-format",
        "--override",
        "--overrides",
        "--prerelease",
        "--prerelease-package",
        "--project",
        "--python-platform",
        "--reinstall-package",
        "--requirements",
        "--resolution",
        "--torch-backend",
        "--upgrade-group",
        "--upgrade-package",
    })
    if spelled in uv_value_options or spelled in _LONG_FLAGS:
        return spelled
    return _pip_long_option_name(spelled)


def _pip_long_option_name(spelled: str) -> str | None:
    if spelled in (pip_options := _PIP_VALUE_OPTIONS | _PIP_LONG_FLAGS):
        return spelled
    match list(_prefixed_options(spelled, pip_options)):
        case [option]:
            return option
        case _:
            return None


def _prefixed_options(spelled: str, options: frozenset[str]) -> frozenset[str]:
    # pip, through optparse, takes any unambiguous prefix of its own long options; "--" alone ends the options
    return frozenset(option for option in options if option.startswith(spelled)) if spelled != "--" else frozenset()


def _unresolved_long_option(argument: str, arguments: Iterator[str]) -> _PipArgument:
    spelled, separator, value = argument.partition("=")
    # an older pip, with fewer options, can take a prefix this table finds ambiguous, so keep it as typed, with the
    # value the option it names there takes; a prefix that could also name a flag, as --b could
    # --break-system-packages, may take none, so the next argument stays its own
    candidates: Final[frozenset[str]] = _prefixed_options(spelled, _PIP_VALUE_OPTIONS | _PIP_LONG_FLAGS)
    if separator and candidates & _PIP_VALUE_OPTIONS:
        return _PipArgument(name=spelled, value=value, separator=separator)
    if candidates and candidates <= _PIP_VALUE_OPTIONS:
        return _PipArgument(name=spelled, value=next(arguments, None))
    # pip rejects an unknown option, so keep it as typed
    return _PipArgument(name=argument)


def _short_options(argument: str, arguments: Iterator[str], *, split_short_equals: bool) -> list[_PipArgument]:
    # optparse reads -qr FILE as -q -r FILE: flags up to the first option taking a value, which takes the rest; pip's
    # and uv's short options together, as neither assigns a letter differently
    for index, letter in enumerate(argument[1:], start=1):
        if letter in "hnqvIUV":
            continue
        if letter not in "bcefiprtCP":
            return [_PipArgument(name=argument)]
        flags: Final[list[_PipArgument]] = [_PipArgument(name=argument[:index])] if index > 1 else []
        name: Final[str] = f"-{letter}"
        if not (attached := argument[index + 1 :]):
            return [*flags, _PipArgument(name=name, value=next(arguments, None))]
        if attached.startswith("="):
            # Raw pip reads -f=DIR as the literal path =DIR. The uv and pipx spellings use "=" as a separator.
            return [*flags, _PipArgument(name=name, value=attached[1:] if split_short_equals else attached)]
        return [*flags, _PipArgument(name=name, value=attached, separator="")]
    return [_PipArgument(name=argument)]


def private_script_options(pip_args: list[str], root: Path, *, uv: bool) -> list[str]:
    """Keep a private script's install and unpacked wheel in its environment.

    :param pip_args: the install options from the command or its record.
    :param root: the private environment.
    :param uv: whether uv installs the wheel.
    :returns: the options for this install.
    """
    arguments, operands = _parse_install_args(pip_args)
    required: list[str] = [f"--prefix={root}"]
    if uv:
        arguments = [arg for arg in arguments if arg.name != "--link-mode"]
        required.append("--link-mode=copy")
        if not uses_uv_no_cache(pip_args):
            required.append("--no-cache")
    else:
        required += ["--no-cache-dir", "--root=/"]
    return with_installer_options([*_render(arguments), *operands], required)


def uses_uv_no_cache(pip_args: list[str]) -> bool:
    """Check for the uv no-cache option or a supported alias.

    :param pip_args: the installer arguments.
    :returns: whether an option disables the uv cache.
    """
    return any(
        argument.name in {"--no-cache", "--no-cache-dir"}
        or (
            argument.value is None
            and argument.name.startswith("-")
            and not argument.name.startswith("--")
            and "n" in argument.name[1:]
        )
        for argument in takewhile(lambda argument: argument.name != "--", _parse_pip_args(pip_args))
    )


def with_installer_options(pip_args: list[str], options: list[str]) -> list[str]:
    """Add installer options without separating an editable flag from its package operand.

    :param pip_args: the installer arguments that precede the package operand.
    :param options: additional installer options to apply.
    :returns: the combined arguments.
    """
    if options and pip_args:
        arguments, operands = _parse_install_args(pip_args)
        if operands:
            separator: Final[int] = len(pip_args) - len(operands)
            return [*pip_args[:separator], *options, *pip_args[separator:]]
        last: Final[_PipArgument] = arguments[-1]
        if last.name in {"-e", "--editable"} and last.value is None:
            return [*pip_args[:-1], *options, pip_args[-1]]
    return [*pip_args, *options]


@dataclass(frozen=True, slots=True, kw_only=True)
class _Pep508:
    requirement: Requirement


@dataclass(frozen=True, slots=True, kw_only=True)
class _Url:
    url: str


@dataclass(frozen=True, slots=True, kw_only=True)
class _LocalPath:
    path: str


_ParsedPackage: TypeAlias = _Pep508 | _Url | _LocalPath


_PARSE_ARGS_WITH_OPERANDS: Final[partial[list[_PipArgument]]] = partial(_parse_pip_args, respect_separator=True)


def validate_private_script_options(pip_args: list[str]) -> None:
    """Reject installer options that redirect the output of a private script installation.

    :param pip_args: the caller's installer options.
    :raises PipxError: when an option selects a different installation or output file.
    """
    arguments, _ = _parse_install_args(pip_args)
    outputs: Final[frozenset[str]] = frozenset({
        *_PIP_DESTINATION_OPTIONS,
        "-p",
        "--python",
        "--report",
        "--log",
        "--log-file",
        "--local-log",
    })
    if output := next((arg.name for arg in arguments if _may_name(arg, outputs)), None):
        msg = f"Cannot use {output} when installing a private script."
        raise PipxError(msg)


def _may_name(  # simplint: ignore[definition-before-use]  # keep the existing option parser in place for #2666
    argument: _PipArgument, options: frozenset[str]
) -> bool:
    # pip 24.0 reads --requirem as --requirement, a prefix the later --requirements-from-script made ambiguous
    return argument.name in options or (
        argument.value is not None
        and argument.name.startswith("--")
        and _long_option_name(argument.name) is None
        and bool(_prefixed_options(argument.name, options))
    )


def preserve_editable_install(
    pip_args: list[str],
    recorded_pip_args: list[str],
    package_name: str | None = None,
    *,
    package_spec: str | None = None,
) -> list[str]:
    """Keep the recorded package editable when the installer options are replaced.

    :param pip_args: the arguments for the new install, before the package spec.
    :param recorded_pip_args: the previous installation arguments.
    :param package_name: the package name used to match uv's per-package overrides.
    :param package_spec: the recorded source of the package.
    :returns: the arguments for the new install, with an editable option when needed.
    """
    if not installs_editable(recorded_pip_args, package_name):
        return pip_args
    parsed: Final[list[_PipArgument]] = _parse_pip_args(pip_args)
    options: Final[list[_PipArgument]] = list(takewhile(lambda argument: argument.name != "--", parsed))
    if _binds_editable_option(options) or _disables_editable(options, package_name):
        return pip_args
    # The backend accepts editable local file URLs through the raw short option.
    flag: Final[str] = "-e" if package_spec and _LOCAL_FILE_URL_PREFIX.match(package_spec) else "--editable"
    positional: Final[list[_PipArgument]] = parsed[len(options) + 1 :]
    if len(options) < len(parsed) and all(not argument.name.startswith("-") for argument in positional):
        consumed: Final[int] = sum(argument.value == "--" and argument.separator is None for argument in options)
        separator: Final[int] = [index for index, arg in enumerate(pip_args) if arg == "--"][consumed]
        # Keep option values equal to "--" while allowing the editable flag to bind the project path.
        return [*pip_args[:separator], *pip_args[separator + 1 :], flag]
    return [*pip_args, flag]


def installs_editable(pip_args: list[str], package_name: str | None = None) -> bool:
    """Return whether pip arguments install the package spec in editable mode.

    :param pip_args: the pip arguments of the install.
    :param package_name: the package name used to match uv's per-package overrides.
    :returns: whether the separate package spec is installed in editable mode.
    """
    options: Final[list[_PipArgument]] = list(takewhile(lambda item: item.name != "--", _parse_pip_args(pip_args)))
    return _binds_editable_option(options) and not _disables_editable(options, package_name)


def _binds_editable_option(options: list[_PipArgument]) -> bool:
    return any(argument.name in {"-e", "--editable"} and argument.value is None for argument in options)


def _disables_editable(options: list[_PipArgument], package_name: str | None) -> bool:
    target: Final[str | None] = canonicalize_name(package_name) if package_name is not None else None
    return any(
        argument.name == "--no-editable"
        or (
            argument.name == "--no-editable-package"
            and argument.value is not None
            and target in map(canonicalize_name, argument.value.split())
        )
        for argument in options
    )


def recordable_pip_args(pip_args: list[str]) -> list[str]:
    """Return the pip arguments to record for a package, without the options that only apply to one install.

    :param pip_args: the pip arguments of the install.
    :returns: the pip arguments to record.
    """
    arguments, operands = _parse_install_args(pip_args)
    return [*_render(_without_one_shot(arguments)), *operands]


def _without_one_shot(arguments: list[_PipArgument]) -> list[_PipArgument]:
    return [argument for argument in arguments if not _may_name(argument, _PIP_ONE_SHOT_OPTIONS)]


def without_requirements(pip_args: list[str]) -> list[str]:
    """Keep installer options for shared pip maintenance.

    :param pip_args: the pip arguments.
    :returns: the options that select neither an app requirement nor its installation directory.
    """
    requirement_options: Final[frozenset[str]] = frozenset({
        "-r",
        "--requirement",
        "--requirements",
        "--requirements-from-script",
        "--group",
        *_PIP_EDITABLE_OPTIONS,
        *_PIP_DESTINATION_OPTIONS,
    })
    options = takewhile(lambda argument: argument.name != "--", _PARSE_ARGS_WITH_OPERANDS(pip_args))
    return _render(
        argument
        for argument in options
        if argument.name.startswith("-") and not _may_name(argument, requirement_options)
    )


def replayable_pip_args(pip_args: list[str], venv_dir: Path) -> list[str]:
    """Return the recorded pip arguments to replay, with relative paths resolved in the environment.

    :param pip_args: the recorded pip arguments.
    :param venv_dir: the directory of the environment that the paths are resolved against.
    :returns: the pip arguments to replay.
    """
    # the record's installer ran in the venv root, so a relative path resolves there, never against the caller's
    # working directory, which another account may control
    arguments, operands = _parse_install_args(pip_args)
    # A flag consumed as an editable value is ambiguous in older records. An explicit path keeps its meaning.
    replay = [
        argument
        for argument in _without_one_shot(arguments)
        if not (
            argument.name == "--editable"
            and argument.separator is None
            and argument.value is not None
            and argument.value.startswith("--")
            and Path(argument.value).name == argument.value
        )
    ]
    return [*_render(_absolute_paths(replay, venv_dir, recorded=True)), *operands]


def installer_source_environment(backend: str, directory: Path | None = None) -> dict[str, str | None]:
    """Anchor installer source variables before running a subprocess in another directory.

    :param backend: the installer whose variable syntax to use.
    :param directory: uv's selected working directory, or None for the caller's.
    :returns: environment overrides for relative source locations.
    """
    base: Final[Path] = Path.cwd() if directory is None else directory
    overrides: Final[dict[str, str | None]] = {}
    paths = ["PIP_CONFIG_FILE", "PIP_CERT", "PIP_CLIENT_CERT"]
    if backend == UV:
        paths += ["UV_CONFIG_FILE", "UV_WORKING_DIR", "UV_WORKING_DIRECTORY"]
    locations = {
        "PIP_INDEX_URL": "",
        "PIP_PYPI_URL": "",
        "PIP_EXTRA_INDEX_URL": " ",
        "PIP_FIND_LINKS": " ",
        "PIP_CONSTRAINT": " ",
        "PIP_BUILD_CONSTRAINT": " ",
        "PIP_REQUIREMENT": " ",
    }
    if backend == UV:
        locations.update({
            "UV_INDEX": " ",
            "UV_DEFAULT_INDEX": "",
            "UV_INDEX_URL": "",
            "UV_EXTRA_INDEX_URL": " ",
            "UV_FIND_LINKS": ",",
            "UV_CONSTRAINT": " ",
            "UV_BUILD_CONSTRAINT": " ",
            "UV_OVERRIDE": " ",
        })
    for key, value in os.environ.items():
        if not value:
            continue
        name = key.upper().replace("-", "_") if key.startswith("PIP_") else key
        if name in paths and not Path(value).is_absolute() and os.path.normcase(value) != os.devnull:
            directory_base = Path.cwd() if name in {"UV_WORKING_DIR", "UV_WORKING_DIRECTORY"} else base
            overrides[key] = str((directory_base / value).absolute())
        elif (
            name in locations and (normalized := _source_environment_value(name, value, base, locations[name])) != value
        ):
            overrides[key] = normalized
    return overrides


def _source_environment_value(name: str, value: str, base: Path, separator: str) -> str:
    if separator == " ":
        tokens = value.split()
    elif separator:
        tokens = value.split(separator)
    else:
        tokens = [value]
    resolved = [
        _source_environment_location(token, base, named=name in {"UV_INDEX", "UV_DEFAULT_INDEX"}) for token in tokens
    ]
    return value if tokens == resolved else separator.join(resolved)


def _source_environment_location(value: str, base: Path, *, named: bool) -> str:
    prefix, separator, location = value.partition("=")
    if not (named and separator and _INDEX_NAME.fullmatch(prefix)):
        prefix, location = "", value
    else:
        prefix += "="
    if not location or location == "-":
        return value
    if named and not prefix and _is_uv_index_name(location):
        return value
    absolute: Final[str] = _absolute_pip_index_path(location, base)
    if absolute == location:
        return value
    path: Final[Path] = Path(absolute)
    return prefix + (path.as_uri() if path.is_absolute() else absolute)


def _is_uv_index_name(location: str) -> bool:
    return location not in {".", ".."} and _INDEX_NAME.fullmatch(location) is not None


def _absolute_pip_index_path(value: str, venv_dir: Path) -> str:
    try:
        url: Final[urllib.parse.SplitResult] = urllib.parse.urlsplit(value)
    except ValueError:
        return value  # pip reports malformed URLs with the option that supplied them
    if not url.scheme:
        return str((venv_dir / value).absolute())
    if url.scheme == "file" and not url.netloc and not Path(urllib.parse.unquote(url.path)).anchor:
        return urllib.parse.urljoin(f"{venv_dir.absolute().as_uri()}/", value)
    return value


def uv_index_names(args: list[str]) -> list[str]:
    """Collect selectors that uv can resolve as configured names or relative directories.

    :param args: installer arguments, including uv's pip-compatible index aliases.
    :returns: the bare selectors that depend on uv's working directory, sorted by name.
    """
    arguments, _ = _parse_install_args(args)
    defaults = [arg.value for arg in arguments if arg.name in {"--default-index", "--index-url", "-i"} and arg.value]
    indexes = [arg.value for arg in arguments if arg.name == "--index" and arg.value]
    candidates = defaults or [os.getenv("UV_DEFAULT_INDEX", "")]
    for index in indexes or [os.getenv("UV_INDEX", "")]:
        candidates.extend(index.split())
    return sorted({name for name in candidates if _is_uv_index_name(name)})


def absolute_pip_index_paths(pip_args: list[str], venv_dir: Path) -> list[str]:
    """Resolve pip index paths before running pip from a different directory.

    :param pip_args: pip's arguments.
    :param venv_dir: the environment directory that relative index locations were resolved against.
    :returns: the arguments with absolute index locations.
    """
    return _render(
        replace(argument, value=_absolute_pip_index_path(argument.value, venv_dir))
        if argument.value
        and (
            argument.name == "-i"
            or _pip_long_option_name(argument.name) in {"--index-url", "--pypi-url", "--extra-index-url"}
        )
        else argument
        for argument in _parse_pip_args(pip_args, split_short_equals=False, respect_separator=True)
    )


def translate_pip_args(pip_args: list[str], backend: str, environment: str) -> tuple[list[str], list[str]]:
    """Translate pip arguments into the options of the backend that installs them.

    :param pip_args: the pip arguments to translate.
    :param backend: the backend that installs the packages.
    :param environment: the name of the environment, for the error message.
    :returns: the translated arguments, and the arguments dropped because the backend has no equivalent.
    :raises PipxError: when a recorded index option or upload cutoff cannot be translated.
    """
    # keeping the recorded index stops a snapshot moved to the other backend from installing from PyPI instead
    to_pip: Final[bool] = backend == PIP
    translated: Final[list[str]] = []
    remaining, dropped = _split_editable_options(pip_args)
    arguments: Final[Iterator[str]] = iter(remaining)
    for argument in arguments:
        flag, value = _split_option(argument if to_pip else _expand_pip_abbreviation(argument), arguments)
        spelling = _VALUE_OPTION_SPELLINGS.get(flag, _NO_CACHE_SPELLINGS.get(flag, (flag, flag)))
        match spelling[0]:
            case "--no-index" | "--require-hashes" | "--no-cache":
                translated.append(spelling[to_pip])
            case "--pre" | "--prerelease" if flag == "--pre" or value == "allow":
                translated.extend(["--pre"] if to_pip else ["--prerelease", "allow"])
            case "--prerelease":
                dropped.extend([flag, value])
            case "--index":
                # uv takes a named index as name=url, and the name means nothing to pip
                name, _, url = value.partition("=")
                translated.extend([spelling[to_pip], url if url and _INDEX_NAME.fullmatch(name) else value])
            case "--find-links":
                # uv splits a --find-links value on commas, pip takes it as one location
                translated.extend(
                    part for link in (value.split(",") if to_pip else [value]) for part in (spelling[to_pip], link)
                )
            case "--default-index" | "--constraints":
                translated.extend([spelling[to_pip], value])
            case "--allow-insecure-host" if "://" not in value:
                # An empty uv host grants no exception, and pip rejects it.
                translated.extend((spelling[to_pip], value) if value else ())
            case "--keyring-provider" if value in {"disabled", "subprocess"}:
                translated.extend([flag, value])
            case "--index-strategy" if value == "unsafe-best-match":
                pass  # pip always picks the best match across its indexes
            case _ if flag in _UV_CONFIG_OPTIONS | _UPLOAD_CUTOFF_OPTIONS or flag in {
                "--allow-insecure-host",
                "--keyring-provider",
                "--index-strategy",
            }:
                raise _untranslatable_installer_policy(environment, backend, flag, value)
            case _:
                dropped.append(argument)
    return translated, dropped


def _split_editable_options(pip_args: list[str]) -> tuple[list[str], list[str]]:
    remaining: Final[list[str]] = []
    dropped: Final[list[str]] = []
    arguments, operands = _parse_install_args(pip_args)
    for argument in arguments:
        # An editable value can look like an option supported by the other backend.
        if _may_name(argument, _PIP_EDITABLE_OPTIONS):
            dropped.extend(argument.tokens)
        else:
            remaining.extend(argument.tokens)
    return remaining, [*dropped, *operands]


def _split_option(  # simplint: ignore[definition-before-use]  # keep the existing option parser in place for #2668
    argument: str, arguments: Iterator[str]
) -> tuple[str, str]:
    flag, separator, value = argument.partition("=") if argument.startswith("--") else (argument[:2], "", argument[2:])
    if flag not in _VALUE_OPTION_SPELLINGS:
        return argument, ""
    # an empty --flag= value is still the value: reading the next argument would swallow the option after it
    return flag, value if separator or value else next(arguments, "")


def _expand_pip_abbreviation(argument: str) -> str:
    # pip accepts any unambiguous prefix of a long option: a pip recording can hold --index-u for --index-url
    flag, separator, value = argument.partition("=")
    if not flag.startswith("--") or (name := _pip_long_option_name(flag)) is None:
        return argument
    return f"{name}{separator}{value}"


def _untranslatable_installer_policy(environment: str, backend: str, flag: str, value: str) -> PipxError:
    policy, limitation = (
        ("upload cutoff", "cannot be translated safely")
        if flag in _UPLOAD_CUTOFF_OPTIONS
        else ("index option", f"has no {backend} equivalent, and dropping it could install from a different index")
    )
    displayed: Final[str] = " ".join(filter(None, (flag, redact_url_credentials(value))))
    return PipxError(
        f"Cannot install {environment} with the {backend} backend: its recorded {policy} {displayed} {limitation}."
    )


def without_editable_pip_args(pip_args: list[str]) -> list[str]:
    """Return the pip arguments without ``--editable`` options and their values.

    :param pip_args: the pip arguments.
    :returns: the pip arguments without editable options.
    """
    arguments, operands = _parse_install_args(pip_args)
    options: Final[list[str]] = _render(
        argument for argument in arguments if not _may_name(argument, _PIP_EDITABLE_OPTIONS)
    )
    return [*options, *operands]


def with_editable_pip_args(pip_args: list[str]) -> list[str]:
    """Set the main package's editable flag while retaining recorded operands.

    :param pip_args: the existing options and operands without editable options.
    :returns: the arguments with a final editable flag for the appended main requirement.
    """
    arguments, operands = _parse_install_args(pip_args)
    # A dash-prefixed operand must remain a path after removing the option separator.
    return [
        *_render(arguments),
        *(cli_operand_path(Path(operand)) if operand.startswith("-") else operand for operand in operands[1:]),
        "--editable",
    ]


def resolve_local_path(package_spec: str) -> str:
    """Return the local path of a package spec, or the spec itself when it names no local path.

    :param package_spec: the spec, which may name a local path that the path form resolves.
    :returns: the path or the spec.
    """
    parsed: Final[_ParsedPackage] = _parse_specifier(package_spec)
    if isinstance(parsed, _LocalPath):
        return parsed.path
    if isinstance(parsed, _Pep508) and parsed.requirement.url:
        return str(parsed.requirement)
    return package_spec


def parse_specifier_for_metadata(package_spec: str, *, base: Path | None = None) -> str:
    """Return the package spec as it is recorded in the metadata, keeping its version specifiers.

    :param package_spec: the spec as the user wrote it, before it is recorded.
    :param base: the installer's working directory, or None to use the caller's.
    :returns: the recorded form of the spec.
    """
    return _parsed_package_to_package_or_url(_parse_specifier(package_spec, base=base), remove_version_specifiers=False)


def parse_specifier_for_upgrade(package_spec: str) -> str:
    """Return the package spec with its version specifiers removed, for upgrades.

    :param package_spec: the spec whose version specifiers are dropped.
    :returns: the spec without version specifiers.
    """
    return _parsed_package_to_package_or_url(_parse_specifier(package_spec), remove_version_specifiers=True)


def source_without_extras(package_spec: str) -> str:
    """Return the package spec without its extras.

    :param package_spec: the spec whose extras are dropped.
    :returns: the spec without extras.
    """
    match _parse_specifier(package_spec):
        case _Pep508(requirement=requirement):
            requirement.extras = set()
            return _package_or_url_from_pep508(requirement)
        case _Url(url=url):
            return url
        case _LocalPath(path=path):
            return split_path_extras(path)[0]


def add_extras(package_or_url: str, package_name: str, extras: set[str]) -> str:
    """Return the package spec with extras added to it.

    :param package_or_url: the package or URL to add the extras to.
    :param package_name: the name of the package, used when the spec is a URL.
    :param extras: the extras to add.
    :returns: the spec with the extras.
    """
    parsed_package: Final[_ParsedPackage] = _parse_specifier(package_or_url)
    if isinstance(parsed_package, _Pep508):
        parsed_package.requirement.extras = _merge_extras(parsed_package.requirement.extras, extras)
        return str(parsed_package.requirement)
    merged: Final[str] = ",".join(sorted(_merge_extras(get_extras(package_or_url), extras)))
    if isinstance(parsed_package, _Url):
        return f"{package_name}[{merged}] @ {parsed_package.url}"
    return f"{split_path_extras(parsed_package.path)[0]}[{merged}]"


def _merge_extras(current: set[str], added: set[str]) -> set[str]:
    # extras names compare case-insensitively and treat - _ . alike (PEP 685), so Jupyter_Extra and jupyter-extra match
    known: Final[set[str]] = {canonicalize_name(extra) for extra in current}
    return current | {extra for extra in added if canonicalize_name(extra) not in known}


def get_extras(package_spec: str) -> set[str]:
    """Return the extras of a package spec.

    :param package_spec: the spec whose extras are read.
    :returns: the extras, empty when there are none.
    """
    # Recorded local sources are absolute. Their extras survive removal of the original wheel or checkout.
    match _LocalPath(path=package_spec) if Path(package_spec).is_absolute() else _parse_specifier(package_spec):
        case _Pep508(requirement=requirement):
            return requirement.extras
        case _LocalPath(path=path):
            from packaging.requirements import Requirement  # ruff:ignore[import-outside-top-level]  # parser slows startup

            return Requirement(f"notapackage{split_path_extras(path)[1]}").extras
        case _Url():
            return set()


def would_replace_direct_source(recorded: str | None, requested: str) -> bool:
    """Check whether a named upgrade request would replace a recorded URL or path with an index package.

    :param recorded: the installed package's recorded requirement.
    :param requested: the requirement passed to the upgrade.
    :returns: whether the upgrade would switch from a direct source to an index.
    """
    return recorded is not None and valid_pypi_name(recorded) is None and valid_pypi_name(requested) is not None


def valid_pypi_name(package_spec: str) -> str | None:
    """Return the normalized name of a PyPI package spec, or None when the name has to come from the package.

    :param package_spec: the spec whose name is normalized.
    :returns: the normalized name, or None when it has to come from the package itself.
    """
    if (package_req := _requirement(package_spec)) is None:
        return None
    # a URL spec can name a package other than the one it points at, and an archive-like name can be a local file;
    # either way the name has to come from the package itself
    if package_req.url or _is_archive_name(package_req.name):
        return None
    return canonicalize_name(package_req.name)


def local_project_name(package_spec: str) -> str | None:
    """Return the name of the project at a local path, from its ``pyproject.toml`` or its wheel.

    :param package_spec: the package spec, which may be a local path.
    :returns: the normalized project name, or None when the spec is not a local project.
    """
    # Path() reads a URL as a relative path (http://host/x is http:/host/x), so files below the working directory could
    # otherwise name the environment for a remote spec
    if not isinstance(parsed := _parse_specifier(package_spec), _LocalPath):
        return None
    return static_project_name(parsed.path) or wheel_project_name(parsed.path)


def static_project_name(package_spec: str) -> str | None:
    """Return the name of a local project from its ``pyproject.toml``, without building it.

    :param package_spec: the path of the project.
    :returns: the normalized project name, or None when the file has no static name.
    """
    try:
        with (Path(split_path_extras(package_spec)[0]) / "pyproject.toml").open("rb") as file:
            pyproject: Final[dict[str, JsonValue]] = tomllib.load(file)
    except (OSError, UnicodeDecodeError, tomllib.TOMLDecodeError):
        return None
    if not (
        _backend_reads_project_table(pyproject.get("build-system"))
        and isinstance(project := pyproject.get("project"), dict)
        and isinstance(name := project.get("name"), str)
        and isinstance(dynamic := project.get("dynamic", []), list)
        and "name" not in dynamic
    ):
        return None
    return _valid_name(name)


def _backend_reads_project_table(build_system: JsonValue) -> bool:
    # older poetry-core, setuptools and flit-core build from their own tables and ignore [project]
    minimum_versions: Final[dict[str, tuple[str, str | None]]] = {
        "flit_core.buildapi": ("flit-core", "3.2"),
        "hatchling.build": ("hatchling", None),
        "pdm.backend": ("pdm-backend", None),
        "poetry.core.masonry.api": ("poetry-core", "2"),
        "setuptools.build_meta": ("setuptools", "61"),
        "uv_build": ("uv-build", None),
    }
    if not (
        isinstance(build_system, dict)
        and "backend-path" not in build_system
        and isinstance(backend := build_system.get("build-backend"), str)
        and (known := minimum_versions.get(backend)) is not None
        and isinstance(requires := build_system.get("requires"), list)
    ):
        return False
    distribution, minimum = known
    return minimum is None or any(
        canonicalize_name(requirement.name) == distribution and _newest_allowed_reaches(requirement.specifier, minimum)
        for requirement in filter(None, (_requirement(entry) for entry in requires if isinstance(entry, str)))
    )


def _newest_allowed_reaches(specifier: SpecifierSet, minimum: str) -> bool:
    from packaging.version import InvalidVersion, Version  # ruff:ignore[import-outside-top-level]  # slows startup

    # an isolated build installs the newest version the specifier allows, so it reaches the minimum when the minimum is
    # allowed or a lower bound already sits at or above it
    if specifier.contains(minimum, prereleases=True):
        return True
    for clause in specifier:
        try:
            if clause.operator in {">=", ">", "==", "===", "~="} and Version(
                clause.version.removesuffix(".*")
            ) >= Version(minimum):
                return True
        except InvalidVersion:
            continue
    return False


def _valid_name(name: str) -> str | None:
    try:
        canonicalize_name(name, validate=True)
    except InvalidName:
        return None
    return name


def wheel_project_name(package_spec: str) -> str | None:
    """Return the name of a wheel from its metadata, without installing it.

    :param package_spec: the path of the wheel.
    :returns: the normalized project name, or None when the file is not a readable wheel.
    """
    if (wheel := Path(split_path_extras(package_spec)[0])).suffix != ".whl":
        return None
    import zipfile  # ruff:ignore[import-outside-top-level]  # slows startup
    from email.parser import BytesHeaderParser  # ruff:ignore[import-outside-top-level]  # slows startup

    try:
        with zipfile.ZipFile(wheel) as archive:
            match [entry for entry in archive.namelist() if _METADATA_PATH.fullmatch(entry)]:
                case [metadata]:
                    name: Final[str | Header | None] = BytesHeaderParser().parsebytes(archive.read(metadata))["Name"]
                case _:
                    return None
    except (OSError, zipfile.BadZipFile):
        return None
    # a non-ASCII header comes back as an email Header object, never a valid project name
    if isinstance(name, str) and _valid_name(name) is not None:
        validate_wheel_source_name(package_spec, name)
        return name
    return None


def validate_wheel_source_name(package_spec: str, name: str) -> None:
    """Check the installer-reported distribution name against the requested wheel filename.

    :param package_spec: the requested package source.
    :param name: the distribution name found in metadata.
    :raises PipxError: when the wheel filename is invalid or names a different distribution.
    """
    match _parse_specifier(package_spec):
        case _LocalPath(path=path):
            location: Final[Path] = Path(split_path_extras(path)[0])
            if location.is_dir():
                return
            filename = location.name
        case _Pep508(requirement=requirement):
            if requirement.url is None:
                return
            filename = _url_archive_name(requirement.url)
        case _Url(url=url):
            filename = _url_archive_name(url)
    if not filename.lower().endswith(".whl"):
        return
    try:
        expected, _, _, _ = parse_wheel_filename(filename)
    except InvalidWheelFilename as error:
        raise PipxError(str(error)) from error
    if expected != canonicalize_name(name):
        msg = f"The wheel filename specifies {expected!r}. Its metadata declares the name {name!r}."
        raise PipxError(msg)


def _url_archive_name(url: str) -> str:
    source: Final[urllib.parse.SplitResult] = urllib.parse.urlsplit(url.partition("; ")[0].strip())
    if "+" in source.scheme:
        return ""
    filename: Final[str] = Path(urllib.parse.unquote(source.path).rstrip("/").rsplit("/", 1)[-1]).name
    if source.scheme == "file" and filename.lower().endswith(".whl"):
        from urllib.request import url2pathname  # ruff:ignore[import-outside-top-level]  # imports HTTP clients

        path: Final[str] = (
            f"//{source.netloc}{source.path}" if source.netloc and source.netloc.lower() != "localhost" else source.path
        )
        if Path(url2pathname(path)).is_dir():
            return ""
    return filename


def reject_relative_snapshot_config_paths(pip_args: list[str]) -> None:
    """Keep snapshot configuration independent of the environment being built.

    :param pip_args: the recorded installer arguments.
    :raises PipxError: when an explicit uv configuration path is relative.
    """
    for argument in _parse_pip_args(pip_args):
        if argument.name == "--":
            break
        if (
            argument.name in {"--config-file", "--project"}
            and argument.value
            and not Path(argument.value).is_absolute()
        ):
            msg = f"Use an absolute path for {argument.name} in the snapshot, or move the option to --pip-args."
            raise PipxError(msg)


def validate_uv_local_source(spec: str) -> None:
    """Refuse blank specifications and local package paths that uv can read as a fragment.

    :param spec: the package specification to pass to uv.
    :raises PipxError: when the specification is blank or a local package path contains a literal hash.
    """
    _reject_blank(spec)
    if "#" not in spec and "%23" not in spec:
        return
    try:
        parsed: Final[_ParsedPackage] = _parse_specifier(spec)
    except PipxError:
        return
    match parsed:
        case _LocalPath(path=path):
            contains_hash = "#" in split_path_extras(path)[0] or "#" in split_path_extras(spec)[0]
        case _Url(url=url):
            contains_hash = _uv_reference_contains_path_hash(url)
        case _Pep508(requirement=requirement):
            contains_hash = _uv_reference_contains_path_hash(requirement.url or "")
    if contains_hash:
        msg = "uv cannot reliably install a local package from a path containing '#'. Use --backend pip."
        raise PipxError(msg)


def _uv_reference_contains_path_hash(url: str) -> bool:
    try:
        parts: Final[urllib.parse.SplitResult] = urllib.parse.urlsplit(url)
    except ValueError:
        return False
    if parts.scheme == "file":
        return "#" in urllib.parse.unquote(parts.path)
    return "#" in url and (not parts.scheme or bool(Path(url).drive)) and Path(url).expanduser().exists()


def uv_local_project(spec: str, base: Path) -> Path | None:
    """Return the directory whose workspace uv discovers for a package operand.

    :param spec: the requirement passed to uv.
    :param base: the installer's working directory.
    :returns: the local project directory, or None for a registry or archive requirement.
    """
    match _parse_specifier(spec, base=base):
        case _LocalPath():
            project = _specifier_path(split_path_extras(spec)[0], base)
        case _Pep508(requirement=requirement):
            if not requirement.url:
                return None
            project = _uv_file_project(requirement.url)
        case _Url(url=url):
            project = _uv_file_project(url)
    return project.absolute() if project is not None and project.is_dir() else None


def _uv_file_project(url: str) -> Path | None:
    parts: Final[urllib.parse.SplitResult] = urllib.parse.urlsplit(url)
    if parts.scheme != "file":
        return None
    from urllib.request import url2pathname  # ruff:ignore[import-outside-top-level]  # loads the HTTP client

    path = parts.path if parts.netloc.lower() in {"", "localhost"} else f"//{parts.netloc}{parts.path}"
    project: Final[Path] = Path(url2pathname(path))
    subdirectories: Final[list[str]] = urllib.parse.parse_qs(parts.fragment).get("subdirectory", [])
    return project / subdirectories[0] if subdirectories else project


def package_spec_satisfied(package_spec: str, package_name: str, installed_version: str, installed_spec: str) -> bool:
    """Return whether an installed package already satisfies a package spec.

    :param package_spec: the package spec to check.
    :param package_name: the name of the installed package.
    :param installed_version: the version of the installed package.
    :param installed_spec: the spec the installed package was installed from, for its extras.
    :returns: whether the installed package satisfies the spec.
    """
    if (
        (requirement := _requirement(package_spec)) is None
        or requirement.url is not None
        or canonicalize_name(requirement.name) != canonicalize_name(package_name)
        or not requirement.specifier.contains(installed_version)
    ):
        return False
    if not requirement.extras:
        return True
    try:
        installed_extras: Final[set[str]] = get_extras(installed_spec)
    except PipxError:
        return False
    return {canonicalize_name(extra) for extra in requirement.extras}.issubset(
        canonicalize_name(extra) for extra in installed_extras
    )


def with_recorded_index(pip_args: list[str], recorded: list[str], venv_dir: Path, backend: str) -> list[str]:
    """Keep the recorded index unless this command selects one.

    :param pip_args: the command's pip arguments.
    :param recorded: the package's recorded pip arguments.
    :param venv_dir: the environment directory.
    :param backend: the package's installer backend.
    :returns: the arguments to pass to the installer.
    :raises PipxError: if a recorded source to replay can be changed by another account.
    """
    return [
        *trusted_recorded_pip_args(kept_recorded_pip_args(pip_args, recorded, backend, backend), venv_dir),
        *pip_args,
    ]


def trusted_recorded_pip_args(pip_args: list[str], venv_dir: Path) -> list[str]:
    """Return the recorded pip arguments when none of them names a location another account can change.

    :param pip_args: the recorded pip arguments.
    :param venv_dir: the directory of the environment.
    :returns: the pip arguments to replay.
    :raises PipxError: when a recorded path is empty or names a location another account can change.
    """
    reject_empty_path_options(pip_args)
    for spec, editable in install_specs(pip_args):
        validate_recorded_source(spec, venv_dir, editable=editable)
    if (source := changeable_recorded_source(pip_args, venv_dir)) is not None:
        msg: Final[str] = (
            f"{venv_dir.name}: refusing to replay {source}, and with it what gets installed. Move the file or "
            "directory to a place only you and root can change, or pass the options again with --pip-args to use "
            "them for this run."
        )
        # a wrapped line would split a long path
        raise PipxError(msg, wrap_message=False)
    return pip_args


def reject_empty_path_options(pip_args: list[str]) -> None:
    """Reject empty installer paths before invoking a backend.

    :param pip_args: the installer arguments.
    :raises PipxError: when a path option has an empty value.
    """
    _reject_empty_paths(_parse_install_args(pip_args)[0])


def install_specs(install_args: list[str]) -> list[tuple[str, bool]]:
    """Return the install specs that pip arguments name, such as requirement files and editable paths.

    :param install_args: the pip arguments of the install.
    :returns: each spec, with whether it is editable.
    """
    specs: Final[list[tuple[str, bool]]] = []
    arguments, operands = _parse_install_args(install_args)
    for argument in arguments:
        if argument.value is not None and _may_name(argument, _PIP_EDITABLE_OPTIONS):
            specs.append((argument.value, True))
        elif not argument.name.startswith("-"):
            specs.append((argument.name, False))
    specs.extend((operand, False) for operand in operands[1:])
    return specs


def validate_recorded_source(spec: str | Path | None, venv_dir: Path, *, editable: bool = False) -> None:
    """Check a package or lock source before sending the recorded value to an installer.

    :param spec: a requirement, a lock file path, or None when the record has no source.
    :param venv_dir: the environment that recorded the source.
    :param editable: whether a bare source operand names an editable project.
    :raises PipxError: when a local source is relative or another account can change it.
    """
    if spec is None:
        return
    path = spec if isinstance(spec, Path) else _recorded_local_path(spec, editable=editable)
    if path is None:
        return
    if not path.is_absolute():
        msg = f"{venv_dir.name}: the recorded local source must be absolute: {redact_url_credentials(str(spec))}"
        raise PipxError(msg, wrap_message=False)
    if (location := changeable_by_others(path)) is not None:
        msg = f"{venv_dir.name}: refusing to replay a recorded source another account can change: {location}"
        raise PipxError(msg, wrap_message=False)


def _recorded_local_path(spec: str, *, editable: bool) -> Path | None:
    requirement = _requirement(spec)
    if requirement is not None and requirement.url is None and not editable and not _is_archive_name(requirement.name):
        return None
    value = requirement.url if requirement is not None and requirement.url is not None else spec
    try:
        url = urllib.parse.urlsplit(value)
    except ValueError:
        msg = f"Unable to parse recorded source: {redact_url_credentials(spec)}"
        raise PipxError(msg) from None
    if url.scheme == "file" or url.scheme.endswith("+file"):
        from urllib.request import url2pathname  # ruff:ignore[import-outside-top-level]  # decode local file URLs

        raw = url.path if url.scheme == "file" else url.path.rsplit("@", 1)[0]
        return Path(url2pathname(f"//{url.netloc}{raw}" if url.netloc and url.netloc.lower() != "localhost" else raw))
    return None if url.scheme and not Path(value).drive else Path(split_path_extras(value)[0])


def changeable_by_others(
    path: Path, *, allow_sticky_ancestors: bool = True, follow_leaf_symlink: bool = True
) -> Path | None:
    """Return the first location along a recorded path that another account can change.

    :param path: the location to check.
    :param allow_sticky_ancestors: whether sticky parents may be trusted when they cannot replace the path.
    :param follow_leaf_symlink: whether the operation reads the target of the last directory entry.
    :returns: the changeable location, or None when none on the path is changeable or on Windows.
    """
    if sys.platform == "win32":
        return None
    trusted: Final[set[int]] = {0, os.geteuid()}
    for location, status, has_child in _path_entries(path.absolute(), follow_leaf_symlink=follow_leaf_symlink):
        if status is None or status.st_uid not in trusted:
            return location
        if stat.S_ISLNK(status.st_mode):
            continue
        sticky = allow_sticky_ancestors and has_child and stat.S_ISDIR(status.st_mode) and status.st_mode & stat.S_ISVTX
        group_write = status.st_mode & stat.S_IWGRP and not private_group(location, status.st_gid)
        if (status.st_mode & stat.S_IWOTH or group_write) and not sticky:
            return location
    return None


def _path_entries(path: Path, *, follow_leaf_symlink: bool) -> Iterator[tuple[Path, os.stat_result | None, bool]]:
    pending: Final[list[tuple[Path, bool]]] = [(path, False)]
    followed: Final[set[tuple[int, int, int, int, bool]]] = set()
    while pending:
        current, has_child = pending.pop()
        for location in (current, *current.parents):
            try:
                status = location.lstat()
            except (FileNotFoundError, NotADirectoryError):
                has_child = False
                continue
            except OSError:
                yield location, None, has_child
                return
            yield location, status, has_child
            inspect_target = has_child
            has_child = True
            if not stat.S_ISLNK(status.st_mode) or (not follow_leaf_symlink and location == path):
                continue
            try:
                # Hard-linked relative symlinks resolve from the directory of each entry.
                parent = location.parent.stat()
                target = location.readlink()
            except OSError:
                yield location, None, inspect_target
                return
            identity = parent.st_dev, parent.st_ino, status.st_dev, status.st_ino, inspect_target
            if identity not in followed:
                followed.add(identity)
                pending.append((location.parent / target, inspect_target))


def private_group(location: Path, gid: int, *, macos: bool = False) -> bool:
    """Return whether only the current account can use the group permissions of a filesystem entry.

    :param location: the entry, as found on disk without following a final symlink.
    :param gid: the entry's group.
    :param macos: whether to accept a group on macOS that no other local login receives, which covers Homebrew's
        group-writable prefix without trusting a group shared with another account.
    :returns: whether the group is the current account's own and no access control list widens it; always False off
        Linux unless ``macos`` is set.
    """
    if sys.platform != "linux" and not macos:
        return False
    import grp  # ruff:ignore[import-outside-top-level]  # only available on POSIX
    import pwd  # ruff:ignore[import-outside-top-level]  # only available on POSIX

    try:
        account: Final[pwd.struct_passwd] = pwd.getpwuid(os.geteuid())
        group: Final[grp.struct_group] = grp.getgrgid(gid)
    except KeyError:
        return False
    if macos:
        return _macos_private_group(
            location, name=account.pw_name, primary_gid=account.pw_gid, uid=account.pw_uid, gid=gid
        )
    if not (
        group.gr_name == account.pw_name
        and account.pw_gid == gid
        and set(group.gr_mem) <= {account.pw_name}
        and _local_account_databases()
        and not _another_login_gets(gid, account.pw_uid)
    ):
        return False
    try:
        os.getxattr(location, "system.posix_acl_access", follow_symlinks=False)
    except OSError as error:
        return error.errno == errno.ENODATA
    # with an access ACL the group bits show the mask over named entries, which can grant any account write access
    return False


def _macos_private_group(location: Path, *, name: str, primary_gid: int, uid: int, gid: int) -> bool:
    # macOS Homebrew prefixes are commonly group-writable with the account's primary group, which is often the shared
    # staff group. Accept it only while no other local login receives the group; macOS has no nsswitch.conf, so its
    # absence means the account list is local.
    local_databases: Final[bool] = _local_account_databases() or not Path("/etc/nsswitch.conf").exists()
    try:
        current_groups: Final[list[int]] = os.getgrouplist(name, primary_gid)
    except (OSError, ValueError):
        return False
    return bool(
        local_databases
        and gid in current_groups
        and not _another_login_gets(gid, uid)
        and _no_group_access_acl(location, ("system.posix_acl_access", "com.apple.acl.text"))
    )


def _no_group_access_acl(location: Path, attributes: tuple[str, ...]) -> bool:
    missing: Final[set[int]] = {errno.ENODATA, errno.ENOTSUP, getattr(errno, "ENOATTR", errno.ENODATA)}
    for attribute in attributes:
        try:
            os.getxattr(location, attribute, follow_symlinks=False)
        except OSError as error:
            if error.errno not in missing:
                return False
        else:
            # an ACL can grant write access to a named account even when the group bits do not show it
            return False
    return True


def _local_account_databases() -> bool:
    # a directory service can leave accounts out of the listing and members out of the group, so the membership check
    # is only complete when every account and group comes from local files
    try:
        configuration: Final[str] = Path("/etc/nsswitch.conf").read_text(encoding="utf-8")
    except (OSError, UnicodeDecodeError):
        return False
    sources: Final[dict[str, list[str]]] = {}
    # glibc reads only newline-terminated lines and lets the last line for a database win
    for line in configuration.split("\n")[:-1]:
        if entry := _NSSWITCH_ENTRY.match(line.partition("#")[0]):
            sources[entry["database"]] = entry["services"].split()
    # initgroups resolves the groups a login gets, so its sources must be local too when it is set
    return {"passwd", "group"} <= sources.keys() and all(
        set(services) <= {"files", "systemd"}
        for database, services in sources.items()
        if database in {"passwd", "group", "initgroups"}
    )


@cache
def _another_login_gets(gid: int, uid: int) -> bool:
    import pwd  # ruff:ignore[import-outside-top-level]  # only available on POSIX

    # getgrouplist takes glibc's initgroups path, which also sees members that nss-systemd adds from userdb drop-ins
    # and systemd-homed records, where getgrgid stops at the files source; an unreachable systemd source still reports
    # success, so those members go unseen during such an outage
    for other in pwd.getpwall():
        if other.pw_uid == uid:
            continue
        # CPython passes the name to getgrouplist as UTF-8, so under another locale encoding it asks about another name
        if os.fsencode(other.pw_name) != other.pw_name.encode("utf-8", "surrogateescape"):
            return True
        try:
            if gid in os.getgrouplist(other.pw_name, other.pw_gid):
                return True
        except ValueError:
            return True
    return False


def changeable_recorded_source(pip_args: list[str], venv_dir: Path) -> str | None:
    """Return the first recorded argument that names a location another account can change.

    :param pip_args: the recorded pip arguments.
    :param venv_dir: the directory of the environment.
    :returns: a description of the argument and its location, or None when no argument is changeable.
    """
    arguments, _ = _parse_install_args(pip_args)
    discover_uv_config: Final[bool] = not any(
        argument.name == "--no-config" or (argument.name == "--config-file" and argument.value)
        for argument in arguments
    )
    for argument in arguments:
        if (location := _changeable_source(argument, venv_dir, discover_uv_config=discover_uv_config)) is not None:
            recorded: Final[str] = " ".join(map(redact_url_credentials, argument.tokens))
            return f"the recorded {recorded}: another account can change {location}"
    return None


def _changeable_source(argument: _PipArgument, base: Path, *, discover_uv_config: bool) -> Path | None:
    if argument.value is None:
        return None
    if argument.name in {"--config-file", "--directory", "--project"}:
        return _changeable_uv_path(base / Path(argument.value).expanduser(), discover=discover_uv_config)
    if _may_name(argument, _PIP_SOURCE_PATH_OPTIONS):
        # uv splits a --find-links value on commas, pip takes it whole
        values: set[str] = {argument.value, *argument.value.split(",")}
    elif _may_name(
        argument,
        frozenset({"-i", "--default-index", "--extra", "--extra-index-url", "--index", "--index-url", "--pypi-url"}),
    ):
        # index options whose value can be a local directory, with pip reading uv's --extra as --extra-index-url; uv
        # takes a named index as name=url
        values = {argument.value}
        for location in argument.value.split() if argument.name == "--index" else (argument.value,):
            name, separator, url = location.partition("=")
            values.add(url if separator and _INDEX_NAME.fullmatch(name) else location)
    else:
        return None
    return next(filter(None, (_changeable_by_others(value, base) for value in sorted(values))), None)


def _changeable_uv_path(path: Path, *, discover: bool) -> Path | None:
    if sys.platform == "win32":
        return None
    # Discovery can read configuration added alongside a protected directory in a sticky parent.
    if (location := changeable_by_others(path, allow_sticky_ancestors=not discover)) is not None:
        return location
    path = path.resolve()
    if (location := changeable_by_others(path, allow_sticky_ancestors=not discover)) is not None or not discover:
        return location
    for ancestor in (path, *path.parents):
        for filename in ("uv.toml", "pyproject.toml"):
            config = ancestor / filename
            if config.is_file() and (location := changeable_by_others(config)) is not None:
                return location
    return None


def _changeable_by_others(value: str, base: Path) -> Path | None:
    url: Final[urllib.parse.SplitResult] = urllib.parse.urlsplit(value)
    if url.scheme not in {"", "file"}:
        return None
    # the installer runs in the venv root, where a relative index directory resolves
    return changeable_by_others(base / (urllib.parse.unquote(url.path) if url.scheme else value))


def kept_recorded_pip_args(
    pip_args: list[str], recorded: list[str], recorded_backend: str, command_backend: str
) -> list[str]:
    """Select recorded arguments that this command still needs.

    :param pip_args: the command's pip arguments.
    :param recorded: the package's recorded pip arguments.
    :param recorded_backend: the backend that recorded the package.
    :param command_backend: the backend that runs this command.
    :returns: recorded arguments the command still needs, including upload cutoffs on a backend change.
    """
    if not pip_args:
        return recorded
    cutoffs: Final[list[str]] = (
        _cross_backend_cutoff_args(pip_args, recorded, command_backend) if recorded_backend != command_backend else []
    )
    # an option that says nothing about the index, such as --no-cache-dir, must not move the package to the default
    # index, where anyone can register its name
    given: Final[set[str]] = {
        _index_option(argument) for argument in _recorded_index_arguments(pip_args, command_backend)
    }
    if given & {"--default-index", "--no-index"}:
        return cutoffs
    if given & {"--config-file", "--no-config"}:
        given.update({"--config-file", "--no-config"})
    # uv refuses an option like --index-strategy given twice, so the command's option replaces the recorded one
    return [
        *_render(
            argument
            for argument in _recorded_index_arguments(recorded, recorded_backend)
            if _index_option(argument) not in given
        ),
        *cutoffs,
    ]


def _cross_backend_cutoff_args(pip_args: list[str], recorded: list[str], command_backend: str) -> list[str]:
    target_cutoff: Final[str] = "--uploaded-prior-to" if command_backend == PIP else "--exclude-newer"
    # A global cutoff cannot replace uv's per-package policy.
    kept: Final[frozenset[str]] = (
        frozenset({"--exclude-newer-package"})
        if any(argument.name == target_cutoff and argument.value for argument in _parse_install_args(pip_args)[0])
        else _UPLOAD_CUTOFF_OPTIONS
    )
    return _render(argument for argument in _parse_install_args(recorded)[0] if argument.name in kept)


def _index_option(argument: _PipArgument) -> str:
    return _VALUE_OPTION_SPELLINGS.get(argument.name, (argument.name, argument.name))[0]


def _recorded_index_arguments(pip_args: list[str], backend: str) -> list[_PipArgument]:
    # pip accepts prefixes such as --index for --index-url; uv gives --index a different meaning
    expanded = [_expand_pip_abbreviation(argument) if backend == PIP else argument for argument in pip_args]
    return _parse_pip_args(extract_index_options(expanded, backend=backend))


def extract_index_options(pip_args: list[str], *, backend: str = PIP, split_short_equals: bool = True) -> list[str]:
    """Return the index options of pip arguments.

    :param pip_args: the pip arguments.
    :param backend: the package installer whose options are accepted.
    :param split_short_equals: treat the equals sign in ``-f=PATH`` as a separator.
    :returns: the index options.
    """
    return _split_index_options(
        pip_args, _UV_CONFIG_OPTIONS if backend == UV else frozenset(), split_short_equals=split_short_equals
    )[0]


def _split_index_options(
    pip_args: list[str],
    connection_options: frozenset[str],
    *,
    split_short_equals: bool = True,
    replacement_index: tuple[str, ...] = (),
    replace_only: set[str] | None = None,
) -> tuple[list[str], list[str]]:
    # pip's and uv's spellings, since a uv environment records options as uv pip install accepts them
    options: Final[frozenset[str]] = frozenset({
        "-f",
        "-i",
        "--allow-insecure-host",
        "--default-index",
        "--extra-index-url",
        "--find-links",
        "--index",
        "--index-strategy",
        "--index-url",
        "--keyring-provider",
        "--no-index",
        "--pypi-url",
        "--trusted-host",
        *connection_options,
    })
    index_args: Final[list[str]] = []
    other_args: Final[list[str]] = []
    arguments, operands = _parse_install_args(pip_args, split_short_equals=split_short_equals)
    for argument in arguments:
        is_index: Final[bool] = argument.name in options
        if is_index and argument.value is None and argument.name not in _LONG_FLAGS:
            msg = f"Missing value for {argument.name!r} in --pip-args."
            raise PipxError(msg)
        selected: Final[bool] = is_index and (replace_only is None or _index_option(argument) in replace_only)
        (index_args if selected else other_args).extend(argument.tokens)
    return index_args, [*other_args, *replacement_index, *operands]


def changeable_advice(location: Path) -> str:
    """Suggest how to make a path pass the pipx trust check.

    :param location: the location another account can change.
    :returns: the sentences to append to an error about it.
    """
    if (temp_variable := _ci_temp_variable(location)) is not None:
        return (
            f"Another account can change {location}. Set PIPX_HOME to a private directory under ${temp_variable} "
            "for this job. To install apps, set PIPX_BIN_DIR to a private directory and add it to PATH. "
            "See https://pipx.pypa.io/latest/how-to/troubleshoot.html#pipx-on-ci."
        )

    if (
        sys.platform == "linux"
        and os.environ.get("GITHUB_ACTIONS") == "true"
        and os.environ.get("HOME") == "/github/home"
        and location.is_relative_to("/github/home")
        and os.geteuid() == 0
    ):
        return (
            f"pipx rejected the permissions on {location}. Set PIPX_HOME to a private directory in the container. "
            "See https://pipx.pypa.io/latest/how-to/troubleshoot.html#pipx-in-containers."
        )

    if (command := write_access_fix(location)) is None:
        return f"Another account can change {location}. Set PIPX_HOME to a directory only you can change."
    return (
        f"pipx rejected the write permissions on {location}. It checks each path component because a private parent "
        f"only restricts access through that directory. Remove group and other write access with `{command}`, "
        "or set PIPX_HOME to a directory only you can change."
    )


def _ci_temp_variable(location: Path) -> str | None:
    if os.environ.get("PIPX_HOME") != "/opt/pipx" or not (
        location == Path("/opt") or location.is_relative_to("/opt/pipx")
    ):
        return None
    if os.environ.get("RUNNER_ENVIRONMENT") == "github-hosted" and os.environ.get("RUNNER_TEMP"):
        return "RUNNER_TEMP"
    if os.environ.get("TF_BUILD") == "True" and os.environ.get("AGENT_TEMPDIRECTORY"):
        return "AGENT_TEMPDIRECTORY"
    return None


def write_access_fix(location: Path) -> str | None:
    """Return the command that takes group and other write access away from a location the current account owns.

    :param location: the location another account can change.
    :returns: the shell command, or None when the location is missing, unreadable, a symlink, owned by another
        account, or changeable for another reason.
    """
    try:
        status: Final[os.stat_result] = location.lstat()
    except OSError:
        return None
    if (
        stat.S_ISLNK(status.st_mode)
        or status.st_uid != os.geteuid()
        or not status.st_mode & (stat.S_IWGRP | stat.S_IWOTH)
    ):
        return None
    return f"chmod g-w,o-w {shlex.quote(str(location))}"


def raw_install_index_args(pip_args: list[str], base: Path, *, backend: str) -> tuple[list[str], Path]:
    """Capture the index arguments and working directory of a raw install.

    :param pip_args: the raw installer arguments.
    :param base: the directory from which the installer is invoked.
    :param backend: the installer backend.
    :returns: the index arguments with absolute paths, and the installer's working directory.
    """
    selected: Final[list[str]] = extract_index_options(pip_args, backend=backend, split_short_equals=backend != PIP)
    arguments: list[_PipArgument] = _parse_pip_args(selected)
    if backend == UV:
        arguments, base = _raw_uv_paths(arguments, base)
    return _render(_absolute_paths(arguments, base, uv_find_links=backend == UV)), base


def _raw_uv_paths(arguments: list[_PipArgument], base: Path) -> tuple[list[_PipArgument], Path]:
    directory: Final[str | None] = next(
        (argument.value for argument in arguments if argument.name == "--directory" and argument.value is not None),
        os.environ.get("UV_WORKING_DIR", os.environ.get("UV_WORKING_DIRECTORY")),
    )
    # uv changes directories before reading config, even when --project sets a different discovery root.
    working_dir: Final[Path] = (base / directory).resolve() if directory else base
    return [
        replace(argument, value=str(working_dir))
        if argument.name == "--directory" and argument.value and argument.value.strip()
        else argument
        for argument in arguments
    ], working_dir


def find_links_locations(pip_args: list[str]) -> list[str]:
    """Return the locations supplied by ``--find-links`` before the option terminator.

    :param pip_args: arguments for pip.
    :returns: the supplied locations in command-line order.
    """
    return [
        argument.value
        for argument in takewhile(lambda argument: argument.name != "--", _parse_pip_args(pip_args))
        if argument.name in {"-f", "--find-links"} and argument.value
    ]


def extract_index_connection_options(pip_args: list[str]) -> list[str]:
    """Select index and connection options for an update check.

    :param pip_args: the install arguments.
    :returns: the index and connection options in their original order.
    :raises PipxError: when an option is missing its value.
    """
    connection_options: Final[frozenset[str]] = frozenset({
        "--cert",
        "--client-cert",
        "--default-timeout",
        "--isolated",
        "--no-proxy-env",
        "--proxy",
        "--retries",
        "--timeout",
    })
    return _split_index_options(pip_args, connection_options | _UV_CONFIG_OPTIONS)[0]


def trusted_recorded_preinstall_packages(specs: list[str] | None, venv_dir: Path) -> list[str]:
    """Return the recorded preinstall requirements when their local sources can be replayed.

    :param specs: the recorded requirements, or None if the record predates preinstall tracking.
    :param venv_dir: the directory of the environment being rebuilt.
    :returns: the requirements to replay.
    :raises PipxError: when the record is invalid or another account can change a source.
    """
    if specs is None:
        msg = (
            f"{venv_dir.name}: this record has no preinstall history. Set preinstall_packages in the install-all "
            "snapshot to the original requirements, or to [] if you used none."
        )
        raise PipxError(msg)
    if not isinstance(specs, list) or any(not isinstance(spec, str) or spec.lstrip().startswith("-") for spec in specs):
        msg = f"{venv_dir.name}: invalid recorded preinstall requirements."
        raise PipxError(msg)
    for spec in specs:
        if (source := _preinstall_local_source(spec)) is None:
            continue
        if not source.is_absolute() or source != source.resolve():
            msg = f"{venv_dir.name}: use the canonical path or file URL for a recorded preinstall source."
            raise PipxError(msg)
        if source.suffix.lower() != ".whl" or not source.is_file():
            msg = f"{venv_dir.name}: recorded local preinstall sources must be built wheels."
            raise PipxError(msg)
        if (location := changeable_by_others(source)) is not None:
            msg = f"{venv_dir.name}: refusing to replay a preinstall source another account can change: {location}"
            raise PipxError(msg, wrap_message=False)
    return specs


def _preinstall_local_source(spec: str) -> Path | None:
    match _parse_specifier(spec):
        case _LocalPath():
            return Path(split_path_extras(spec)[0])
        case _Pep508(requirement=requirement):
            if requirement.url is None:
                return None
            url = requirement.url
        case _Url(url=url):
            pass
    try:
        source: Final[urllib.parse.SplitResult] = urllib.parse.urlsplit(url)
    except ValueError:
        msg = f"Unable to parse package spec: {redact_url_credentials(spec)}"
        raise PipxError(msg) from None
    if not source.scheme:
        msg = f"Preinstall direct references need an absolute URL: {redact_url_credentials(spec)}"
        raise PipxError(msg)
    if source.scheme.endswith("+file"):
        msg = "Recorded preinstall packages from local version-control repositories need a built distribution."
        raise PipxError(msg)
    if source.scheme == "file":
        path: Final[str] = urllib.parse.unquote(source.path)
        if sys.platform == "win32":
            if source.netloc and source.netloc.lower() != "localhost":
                return Path(f"//{source.netloc}{path}")
            return Path(path.removeprefix("/"))
        return Path(path)
    return None


def replace_index_options(pip_args: list[str], index_args: list[str]) -> list[str]:
    """Record a new index selection or update connection options for the recorded indexes.

    :param pip_args: the pip arguments.
    :param index_args: the index options to use instead.
    :returns: the pip arguments with the new index options.
    """
    given: Final[set[str]] = {_index_option(argument) for argument in _parse_pip_args(index_args)}
    return _split_index_options(
        pip_args,
        _UV_CONFIG_OPTIONS,
        replacement_index=tuple(index_args),
        replace_only=given
        if given and given <= {"--allow-insecure-host", "--index-strategy", "--keyring-provider"}
        else None,
    )[1]


def drop_main_editable(pip_args: list[str]) -> list[str]:
    """Keep installer arguments that apply when installing a separate prerequisite.

    :param pip_args: the installer arguments for the main package.
    :returns: the installer arguments without a trailing editable flag for the main package.
    """
    options: Final[list[_PipArgument]] = list(takewhile(lambda item: item.name != "--", _parse_pip_args(pip_args)))
    if not _binds_editable_option(options):
        return pip_args
    tail: Final[str] = pip_args[-1]
    if tail.startswith("--") or tail == "-e":
        return pip_args[:-1]
    return [*pip_args[:-1], tail[:-1]]


def fix_package_name(package_or_url: str, package_name: str) -> str:
    """Return the package spec with the name that the package declares, when the spec names another package.

    :param package_or_url: the package spec or URL.
    :param package_name: the name the package is expected to have.
    :returns: the spec with the corrected name.
    """
    if (package_req := _requirement(package_or_url)) is None:
        return package_or_url

    if _is_archive_name(package_req.name):
        return str(package_req)

    if canonicalize_name(package_req.name) != canonicalize_name(package_name):
        _LOGGER.warning(
            pipx_wrap(
                f"""
                {HAZARD}  Name supplied in package specifier was
                {package_req.name!r} but package found has name {package_name!r}.
                Using {package_name!r}.
                """,
                subsequent_indent=" " * 4,
                stream=sys.stderr,
            )
        )
    package_req.name = package_name

    return str(package_req)


def assert_single_pip_cutoff(pip_args: list[str], cooldown_days: int | None) -> None:
    """Reject an explicit pip upload cutoff when pipx will supply a cooldown.

    :param pip_args: the installer arguments.
    :param cooldown_days: the cooldown pipx would apply in days.
    :raises PipxError: when both settings specify the upload cutoff.
    """
    if cooldown_days and split_pip_upload_cutoff(pip_args)[1]:
        msg = "pip cannot use --uploaded-prior-to together with a pipx cooldown. Set --cooldown 0 or omit it."
        raise PipxError(msg)


def split_pip_upload_cutoff(pip_args: list[str]) -> tuple[list[str], bool]:
    """Separate an explicit upload cutoff from shared pip's bootstrap arguments.

    :param pip_args: the arguments for pip install.
    :returns: the arguments without upload cutoffs and whether a cutoff was present.
    """
    remaining: Final[list[str]] = []
    has_cutoff = False
    positional = False
    for argument in _parse_pip_args(pip_args):
        if not positional and argument.name == "--uploaded-prior-to":
            has_cutoff = True
            continue
        positional |= argument.name == "--"
        remaining.extend(argument.tokens)
    return remaining, has_cutoff


__all__ = [
    "absolute_path_pip_args",
    "absolute_pip_index_paths",
    "add_extras",
    "assert_single_pip_cutoff",
    "changeable_advice",
    "changeable_by_others",
    "changeable_recorded_source",
    "drop_main_editable",
    "extract_index_connection_options",
    "extract_index_options",
    "find_links_locations",
    "fix_package_name",
    "get_extras",
    "install_specs",
    "installer_source_environment",
    "installs_editable",
    "kept_recorded_pip_args",
    "local_project_name",
    "looks_like_requirement",
    "package_spec_satisfied",
    "parse_specifier_for_install",
    "parse_specifier_for_metadata",
    "parse_specifier_for_upgrade",
    "preserve_editable_install",
    "private_group",
    "private_script_options",
    "raw_install_index_args",
    "recordable_pip_args",
    "reject_empty_path_options",
    "reject_relative_snapshot_config_paths",
    "replace_index_options",
    "replayable_pip_args",
    "resolve_local_path",
    "source_without_extras",
    "split_path_extras",
    "split_pip_upload_cutoff",
    "static_project_name",
    "translate_pip_args",
    "trusted_recorded_pip_args",
    "trusted_recorded_preinstall_packages",
    "uses_uv_no_cache",
    "uv_index_names",
    "uv_local_project",
    "uv_run_option_value",
    "valid_pypi_name",
    "validate_private_script_options",
    "validate_recorded_source",
    "validate_uv_local_source",
    "validate_wheel_source_name",
    "wheel_project_name",
    "with_editable_pip_args",
    "with_installer_options",
    "with_recorded_index",
    "without_editable_pip_args",
    "without_requirements",
    "would_replace_direct_source",
    "write_access_fix",
]
