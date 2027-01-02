from __future__ import annotations

__lazy_modules__ = [
    "base64",
    "packaging.specifiers",
    "packaging.utils",
    "pathlib",
    "pipx.package_specifier",
    "pipx.paths",
    "pipx.redact",
    "pipx.subprocess_runner",
    "pipx.util",
    "tempfile",
    "tomllib",
    "urllib.parse",
]

import base64
import re
import stat
import sys
import tomllib
import urllib.parse
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path
from tempfile import TemporaryDirectory
from typing import TYPE_CHECKING, Final, cast

from packaging.specifiers import InvalidSpecifier, SpecifierSet
from packaging.utils import InvalidName, canonicalize_name

from pipx.package_specifier import (
    looks_like_requirement,
    private_script_options,
    split_path_extras,
    validate_private_script_options,
)
from pipx.paths import CTX
from pipx.redact import redact_url_credentials
from pipx.subprocess_runner import private_installer_staging
from pipx.util import PipxError

if TYPE_CHECKING:
    from collections.abc import Generator
    from http.client import HTTPMessage, HTTPResponse
    from typing import IO
    from urllib.request import HTTPRedirectHandler, Request
    from urllib.response import addinfourl
    from zipfile import ZipFile

    from pipx.result import JsonValue


_INLINE_METADATA: Final[re.Pattern[str]] = re.compile(
    r"""
    ^\#\ ///\ (?P<type>[a-zA-Z0-9-]+)$ \s  # opening line naming the metadata type
    (?P<content> (^\#(?:|\ .*)$ \s)+ )       # each commented line, empty ones included
    ^\#\ ///$                                # closing line
    """,
    re.VERBOSE | re.MULTILINE,
)
_DISTRIBUTION_SEPARATOR: Final[re.Pattern[str]] = re.compile(r"[-_.]+")


@contextmanager
def installable_script(
    package_name: str, package_or_url: str, expected_apps: tuple[str, ...], *, directory: Path | None = None
) -> Generator[str, None, None]:
    """Yield the requirement to install for a package spec, writing a script to a wheel when the spec is a script.

    :param package_name: the name of the package the script provides.
    :param package_or_url: the package spec or URL, or the path of a script.
    :param expected_apps: the apps the user expects the package to provide.
    :param directory: the private replay directory when other packages need the same wheel.
    :yields: the requirement to install, the spec itself when it is not a script.
    :raises PipxError: when the script provides a different package than package_name.
    """
    if (resolved_name := script_name_from_spec(package_or_url, expected_apps)) is None:
        yield package_or_url
        return
    if canonicalize_name(package_name) != resolved_name:
        msg = f"Script app {resolved_name!r} does not match package name {package_name!r}."
        raise PipxError(msg)

    from pipx.cache_key import read_or_create_secret  # ruff:ignore[import-outside-top-level]  # secrets loads hashlib

    script: Final[_Script] = _read_script(package_or_url, expected_apps)
    try:
        secret: Final[bytes] = read_or_create_secret(CTX.home / ".script-key")
    except OSError as error:
        msg = f"Could not read or create the script version key in {CTX.home}: {error}"
        raise PipxError(msg) from error
    with TemporaryDirectory(prefix="pipx-script-", dir=directory) as temporary:
        yield str(_write_wheel(Path(temporary), package_name, script, secret))


def script_name_from_spec(package_spec: str, expected_apps: tuple[str, ...]) -> str | None:
    """Return the canonical name of the app that a script spec provides.

    :param package_spec: the package spec, which may be a script.
    :param expected_apps: the apps the user expects, at most one.
    :returns: the canonical name of the script, or None when the spec is not a script.
    :raises PipxError: when more than one app is expected or the app name is not a valid distribution name.
    """
    if not is_script_spec(package_spec):
        return None
    if len(expected_apps) > 1:
        msg = "A script can provide one --app name."
        raise PipxError(msg)
    app: Final[str] = _script_app(package_spec, expected_apps)
    try:
        return canonicalize_name(app, validate=True)
    except InvalidName as error:
        msg = (
            f"Invalid script app name {app!r}: use ASCII letters, digits, '.', '_' and '-', and start and end with a"
            " letter or digit. Pass --app to choose another name."
        )
        raise PipxError(msg) from error


def is_script_spec(package_spec: str) -> bool:
    """Return whether a package spec is a script, a local ``.py`` file or an HTTP URL to one.

    :param package_spec: the package spec to check.
    :returns: whether the spec is a script.
    """
    if local_script(package_spec) is not None:
        return True
    try:
        parsed: Final[urllib.parse.SplitResult] = urllib.parse.urlsplit(package_spec)
    except ValueError:
        return False
    return bool(parsed.netloc) and parsed.scheme in {"http", "https"} and parsed.path.lower().endswith(".py")


def local_script(package_spec: str) -> Path | None:
    """Return the path of a local script that a package spec names.

    :param package_spec: the package spec to check.
    :returns: the resolved path of the script, or None when the spec names no local file.
    """
    try:
        scheme = urllib.parse.urlsplit(package_spec).scheme
    except ValueError:
        return None
    if scheme and not Path(package_spec).drive:
        return None
    if looks_like_requirement(package_spec) or split_path_extras(package_spec)[1]:
        return None
    path: Final[Path] = Path(package_spec).expanduser()
    # a bare name is a package on the index, as pip reads it, so a file in the working directory must not shadow it
    if path.is_file() and (
        path.suffix.lower() == ".py"
        or (not path.suffix and package_spec != path.name and _has_inline_script_metadata(path))
    ):
        return path.resolve()
    return None


def _has_inline_script_metadata(path: Path) -> bool:
    try:
        content: Final[str] = read_script_file(path)
    except PipxError:
        return False
    return any(match.group("type") == "script" for match in _INLINE_METADATA.finditer(content))


def read_script_file(path: Path) -> str:
    """Read a local script or named pipe as UTF-8.

    :param path: the script path.
    :returns: the content with any leading byte order mark removed.
    :raises PipxError: when the script cannot be read or decoded as UTF-8.
    """
    # The utf-8-sig decoder can discard a truncated byte order mark without reporting invalid UTF-8.
    return _read_script_text(path).removeprefix("\ufeff")


def _read_script_text(path: Path) -> str:
    try:
        return path.read_text(encoding="utf-8")
    except (OSError, UnicodeDecodeError) as error:
        msg = f"Unable to read script {path}: {error}"
        # Wrapping would split a long path.
        raise PipxError(msg, wrap_message=False) from error


def _script_app(package_spec: str, expected_apps: tuple[str, ...]) -> str:
    if expected_apps:
        return expected_apps[0]
    parsed: Final[urllib.parse.SplitResult] = urllib.parse.urlsplit(package_spec)
    return Path(parsed.path).stem if parsed.scheme in {"http", "https"} else Path(package_spec).expanduser().stem


def _read_script(package_or_url: str, expected_apps: tuple[str, ...]) -> _Script:
    content: Final[str] = (
        read_script_file(script)
        if (script := local_script(package_or_url)) is not None
        else download_script(package_or_url)
    )
    try:
        metadata: Final[ScriptMetadata | None] = read_script_metadata(content)
    except ValueError as error:
        msg = f"Invalid inline metadata in script {redact_url_credentials(package_or_url)}: {error}."
        raise PipxError(msg) from error
    if metadata is None:
        msg = f"Script {redact_url_credentials(package_or_url)} has no PEP 723 inline metadata block."
        raise PipxError(msg)
    return _Script(app=_script_app(package_or_url, expected_apps), content=content, metadata=metadata)


def download_script(url: str) -> str:
    """Download a script from a URL.

    :param url: the URL of the script.
    :returns: the content of the script.
    :raises PipxError: when the URL carries credentials, redirects to a disallowed scheme, or the download fails.
    """
    from http.client import HTTPException  # ruff:ignore[import-outside-top-level]  # slows startup
    from urllib.error import HTTPError  # ruff:ignore[import-outside-top-level]  # slows startup

    try:
        _reject_http_credentials(url)
        with _urlopen(url, timeout=30) as response:
            data: Final[bytes] = _read_script_response(url, response)
            # Python reads a byte order mark at the start of a source file as an encoding marker; the script's text
            # must not carry it, as ``python -c`` rejects it as a character
            return data.decode(response.headers.get_content_charset() or "utf-8").removeprefix("\ufeff")
    # a body in another encoding than declared, an unknown charset name, or a malformed URL fails outside OSError
    except (OSError, HTTPException, ValueError, LookupError) as error:
        if isinstance(error, HTTPError):
            error.close()
        detail: Final[str] = str(error)
        redacted: Final[str] = redact_url_credentials(detail)
        msg = f"Unable to read script {redact_url_credentials(url)}: {redacted}"
        # The traceback would otherwise put the original URL in the log.
        raise PipxError(msg) from (error if detail == redacted else None)


def _reject_http_credentials(url: str) -> None:
    # urllib's HTTP handler keeps the userinfo in the host it connects to (python/cpython#78809), so credentials never
    # authenticate the download and a failed host:port split puts the password into the error message; its FTP handler
    # does log in with them
    if (parts := urllib.parse.urlsplit(url)).scheme in {"http", "https"} and parts.username is not None:
        msg = f"Script URL {redact_url_credentials(url)} must not contain credentials."
        raise PipxError(msg)


def _urlopen(  # simplint: ignore[single-caller-helper]  # tests replace this transport to exercise download behavior
    url: str, *, timeout: float
) -> HTTPResponse | addinfourl:
    from urllib.request import build_opener  # ruff:ignore[import-outside-top-level]  # pulls in http.client, slows startup

    return build_opener(_redirect_handler()).open(url, timeout=timeout)


def _redirect_handler() -> HTTPRedirectHandler:
    from urllib.request import HTTPRedirectHandler  # ruff:ignore[import-outside-top-level]  # slows startup

    class _ScriptRedirectHandler(HTTPRedirectHandler):
        def http_error_302(
            self,
            req: Request,
            fp: IO[bytes],
            code: int,
            msg: str,
            headers: HTTPMessage,
        ) -> addinfourl | None:
            try:
                return super().http_error_302(req, fp, code, msg, headers)
            except ValueError:
                fp.close()
                raise

        http_error_301 = http_error_303 = http_error_307 = http_error_308 = http_error_302

        def redirect_request(  # ruff:ignore[too-many-parameters,too-many-positional-parameters]  # overrides stdlib signature
            self,
            req: Request,
            fp: IO[bytes],
            code: int,
            msg: str,
            headers: HTTPMessage,
            newurl: str,
        ) -> Request | None:
            try:
                _reject_redirect(req.full_url, newurl)
                _reject_http_credentials(newurl)
            except PipxError:
                fp.close()
                raise
            return super().redirect_request(req, fp, code, msg, headers, newurl)

    return _ScriptRedirectHandler()


def _reject_redirect(source_url: str, target_url: str) -> None:
    source_scheme: Final[str] = urllib.parse.urlsplit(source_url).scheme
    target_scheme: Final[str] = urllib.parse.urlsplit(target_url).scheme
    allowed: Final[set[str]] = {"https"} if source_scheme == "https" else {"http", "https"}
    if source_scheme not in {"http", "https"} or target_scheme not in allowed:
        msg = (
            f"Refusing to follow redirect from {redact_url_credentials(source_url)} to "
            f"{redact_url_credentials(target_url)}."
        )
        raise PipxError(msg)


def _read_script_response(url: str, response: HTTPResponse | addinfourl) -> bytes:
    from http.client import HTTPResponse  # ruff:ignore[import-outside-top-level]  # slows startup

    # A closed connection cannot distinguish a complete script from an interrupted download.
    if isinstance(response, HTTPResponse) and response.length is None and not response.chunked:
        msg = f"Script {redact_url_credentials(url)} must be served with a Content-Length or chunked transfer encoding."
        raise PipxError(msg)
    max_script_bytes: Final[int] = 10 * 1024 * 1024
    data: Final[bytes] = response.read(max_script_bytes + 1)
    if len(data) > max_script_bytes:
        msg = f"Script {redact_url_credentials(url)} is larger than {max_script_bytes} bytes; refusing to download it."
        raise PipxError(msg)
    # read(amt) returns a body cut short of its Content-Length without raising (python/cpython#115997) and leaves the
    # missing byte count in length, which file:// responses lack; a script missing its tail can still run halfway
    if missing := getattr(response, "length", None):
        msg = f"Script {redact_url_credentials(url)} ended {missing} bytes short of its Content-Length."
        raise PipxError(msg)
    return data


def read_script_metadata(content: str | Path) -> ScriptMetadata | None:
    """Return the inline metadata of a script, from its ``# /// script`` block.

    :param content: the script text, or the path of the script.
    :returns: the metadata, or None when the script has no ``script`` block.
    :raises ValueError: when the script uses the obsolete ``pyproject`` block or its block is malformed.
    :raises PipxError: when the script cannot be read or its metadata cannot be parsed.
    """
    text: Final[str] = _read_script_text(content) if isinstance(content, Path) else content
    normalized_text: Final[str] = text.removeprefix("\ufeff").replace("\r\n", "\n")
    matches: Final[list[re.Match[str]]] = [
        match for match in _INLINE_METADATA.finditer(normalized_text) if match.group("type") == "script"
    ]
    if not matches:
        if any(match.group("type") == "pyproject" for match in _INLINE_METADATA.finditer(normalized_text)):
            msg = "Use `# /// script` instead of the obsolete `# /// pyproject` metadata block"
            raise ValueError(msg)
        return None
    if len(matches) > 1:
        msg = "Multiple `# /// script` metadata blocks found"
        raise ValueError(msg)

    raw: Final[dict[str, JsonValue]] = tomllib.loads(
        "".join(
            line[2:] if line.startswith("# ") else line[1:]
            for line in matches[0].group("content").splitlines(keepends=True)
        )
    )
    dependencies: Final[JsonValue] = raw.get("dependencies", [])
    if not isinstance(dependencies, list) or not all(isinstance(dependency, str) for dependency in dependencies):
        msg = "Inline script `dependencies` must be an array of strings."
        raise PipxError(msg)
    from packaging.requirements import (  # ruff:ignore[import-outside-top-level]  # parser slows startup
        InvalidRequirement,
        Requirement,
    )

    normalized: Final[list[str]] = []
    try:
        for dependency in cast("list[str]", dependencies):
            normalized.append(str(Requirement(dependency)))
    except InvalidRequirement as error:
        msg = f"Invalid requirement {redact_url_credentials(dependency)}: {redact_url_credentials(str(error))}"
        # packaging quotes the requirement in its message, so chaining it would log the credentials with the traceback
        raise PipxError(msg) from None

    tool: Final[JsonValue] = raw.get("tool")
    uv: Final[JsonValue] = tool.get("uv") if isinstance(tool, dict) else None
    indexes: Final[JsonValue] = uv.get("index") if isinstance(uv, dict) else None
    index_cutoffs: Final[bool] = isinstance(indexes, list) and any(
        isinstance(index, dict) and ("exclude-newer" in index or bool(index.get("exclude-newer-package")))
        for index in indexes
    )
    return ScriptMetadata(
        dependencies=tuple(normalized),
        requires_python=_normalize_requires_python(raw.get("requires-python")),
        has_uv_settings=isinstance(tool, dict) and "uv" in tool,
        has_uv_cutoff_overrides=index_cutoffs or (isinstance(uv, dict) and bool(uv.get("exclude-newer-package"))),
        follows_byte_order_mark=text.startswith("\ufeff") and matches[0].start() == 0,
    )


@dataclass(frozen=True, slots=True, kw_only=True)
class ScriptMetadata:
    """Inline metadata of a script: its dependencies and the Python it requires.

    :param dependencies: the requirements the script declares.
    :param requires_python: the Python version the script requires, or None.
    :param has_uv_settings: whether the script declares inline uv settings.
    :param has_uv_cutoff_overrides: whether uv can apply an inline upload cutoff to a package or index.
    :param follows_byte_order_mark: whether a byte order mark directly precedes the block, which hides it from uv.
    """

    dependencies: tuple[str, ...]
    requires_python: str | None
    has_uv_settings: bool = False
    has_uv_cutoff_overrides: bool = False
    follows_byte_order_mark: bool = False


def _normalize_requires_python(value: JsonValue) -> str | None:
    if value is None:
        return None
    if not isinstance(value, str):
        msg = "Inline script `requires-python` must be a string."
        raise PipxError(msg)
    try:
        return str(SpecifierSet(value))
    except InvalidSpecifier as error:
        msg = f"Invalid `requires-python` value {value}: {error}"
        raise PipxError(msg) from error


@dataclass(frozen=True, slots=True, kw_only=True)
class _Script:
    app: str
    content: str
    metadata: ScriptMetadata


def _write_wheel(directory: Path, package_name: str, script: _Script, secret: bytes) -> Path:
    import hmac  # ruff:ignore[import-outside-top-level]  # loads OpenSSL, slows CLI startup
    from zipfile import ZIP_DEFLATED, ZipFile  # ruff:ignore[import-outside-top-level]  # slows startup

    digest: Final[str] = hmac.digest(secret, script.content.encode(), "sha256").hex()[:12]
    version: Final[str] = f"0+{digest}"
    distribution: Final[str] = _DISTRIBUTION_SEPARATOR.sub("_", package_name)
    module: Final[str] = f"_pipx_script_{distribution}"
    stem: Final[str] = f"{distribution}-{version}"
    dist_info: Final[str] = f"{stem}.dist-info"
    members: Final[dict[str, bytes]] = {
        f"{module}/__init__.py": b"",
        f"{module}/_runner.py": b"""import runpy
from pathlib import Path


def main() -> None:
    runpy.run_path(str(Path(__file__).with_name("_script.py")), run_name="__main__")


__all__ = [
    "main",
]
""",
        f"{module}/_script.py": script.content.encode(),
        f"{dist_info}/entry_points.txt": f"[console_scripts]\n{script.app} = {module}._runner:main\n".encode(),
        f"{dist_info}/METADATA": _metadata(package_name, version, script.metadata),
        f"{dist_info}/WHEEL": b"Wheel-Version: 1.0\nGenerator: pipx\nRoot-Is-Purelib: true\nTag: py3-none-any\n",
    }
    record: Final[str] = f"{dist_info}/RECORD"
    wheel: Final[Path] = directory / f"{stem}-py3-none-any.whl"
    with ZipFile(wheel, "w", compression=ZIP_DEFLATED) as archive:
        for name, data in members.items():
            _write_member(archive, name, data)
        archive.writestr(
            record,
            "".join([
                *(f"{name},sha256={_digest(data)},{len(data)}\n" for name, data in members.items()),
                f"{record},,\n",
            ]),
        )
    return wheel


def _metadata(package_name: str, version: str, metadata: ScriptMetadata) -> bytes:
    lines: Final[list[str]] = ["Metadata-Version: 2.3", f"Name: {package_name}", f"Version: {version}"]
    if metadata.requires_python is not None:
        lines.append(f"Requires-Python: {metadata.requires_python}")
    lines.extend(f"Requires-Dist: {dependency}" for dependency in metadata.dependencies)
    return "\n".join([*lines, "", ""]).encode()


def _write_member(archive: ZipFile, name: str, data: bytes) -> None:
    from zipfile import ZIP_DEFLATED, ZipInfo  # ruff:ignore[import-outside-top-level]  # slows startup

    info: Final[ZipInfo] = ZipInfo(name)
    info.create_system = 3
    info.external_attr = (stat.S_IFREG | 0o644) << 16
    archive.writestr(info, data, compress_type=ZIP_DEFLATED)


def _digest(data: bytes) -> str:
    import hashlib  # ruff:ignore[import-outside-top-level]  # loads OpenSSL, slows startup

    return base64.urlsafe_b64encode(hashlib.sha256(data).digest()).rstrip(b"=").decode()


@contextmanager
def script_installer_args(
    source: str | None, root: Path, pip_args: list[str], *, uv: bool, private: bool = False
) -> Generator[list[str]]:
    """Protect a local script whose source or containing directory restricts access.

    :param source: the requirement being installed.
    :param root: the environment receiving it.
    :param pip_args: the caller's installer options.
    :param uv: whether uv installs the requirement.
    :param private: whether a resolver constraint can select an already staged private script.
    :yields: the effective installer options.
    :raises PipxError: when pipx cannot protect the script.
    """
    if private:
        validate_private_script_options(pip_args)
    elif source is None or not validate_script_install(source, pip_args):
        yield pip_args
        return
    args: Final[list[str]] = private_script_options(pip_args, root, uv=uv)
    try:
        root.chmod(stat.S_IMODE(root.stat().st_mode) & ~(stat.S_IRWXG | stat.S_IRWXO))
    except OSError as error:
        msg = f"Could not protect the private script environment {root.name}: {error}"
        raise PipxError(msg) from error
    with private_installer_staging(root):
        yield args


def validate_script_install(source: str, pip_args: list[str]) -> bool:
    """Check whether a script requires owner-only storage before running the installer.

    :param source: the requirement being installed.
    :param pip_args: the requested installer options.
    :returns: whether the source permissions restrict access.
    :raises PipxError: when the requested installation would expose the script.
    """
    if sys.platform == "win32" or (path := local_script(source)) is None:
        return False
    try:
        public: Final[bool] = bool(path.stat().st_mode & stat.S_IROTH) and all(
            parent.stat().st_mode & stat.S_IXOTH for parent in path.parents
        )
    except OSError as error:
        msg = f"Could not check permissions for {path}: {error}"
        raise PipxError(msg) from error
    if public:
        return False
    if CTX.is_global:
        msg = f"Cannot install private script {path} globally. Install it for your account."
        raise PipxError(msg)
    validate_private_script_options(pip_args)
    return True


__all__ = [
    "ScriptMetadata",
    "download_script",
    "installable_script",
    "is_script_spec",
    "local_script",
    "read_script_file",
    "read_script_metadata",
    "script_installer_args",
    "script_name_from_spec",
    "validate_script_install",
]
