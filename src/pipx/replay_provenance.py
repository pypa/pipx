from __future__ import annotations

__lazy_modules__ = [
    "base64",
    "csv",
    "hashlib",
    "io",
    "json",
    "packaging.requirements",
    "pathlib",
    "pipx.fanout",
    "pipx.package_specifier",
    "pipx.redact",
    "pipx.script",
    "pipx.util",
    "tempfile",
    "urllib.parse",
]

import base64
import csv
import hashlib
import io
import json
import os
import re
import stat
from pathlib import Path
from tempfile import mkstemp
from typing import TYPE_CHECKING, Final
from urllib.parse import urldefrag, urlsplit

from packaging.requirements import InvalidRequirement, Requirement

from pipx.fanout import uninterrupted
from pipx.package_specifier import source_without_extras, valid_pypi_name
from pipx.redact import has_url_credentials
from pipx.script import is_script_spec
from pipx.util import PipxError

if TYPE_CHECKING:
    from pipx.venv import Venv


def restore_replay_provenance(venv: Venv, name: str, original_spec: str, bound_spec: str) -> bool:
    """Keep a private replay wheel out of installed distribution metadata.

    :param venv: the environment containing the installed wheel.
    :param name: the installed distribution name.
    :param original_spec: the requested registry requirement or original direct wheel.
    :param bound_spec: the requirement given to the installer.
    :returns: whether the installed provenance identified the selected wheel.
    :raises PipxError: if the installed provenance cannot be updated safely.
    """
    if is_script_spec(original_spec):
        return False
    try:
        requirement: Final[Requirement] = Requirement(bound_spec)
    except InvalidRequirement:
        return False
    url, fragment = urldefrag(requirement.url or "")
    location = urlsplit(url)
    if (
        location.scheme not in {"file", "http", "https"}
        or not location.path.lower().endswith(".whl")
        or has_url_credentials(url)
        or not _SHA256.fullmatch(fragment)
    ):
        return False

    matched = False
    root: Final[Path] = venv.root.resolve()
    for directory in venv.distribution_records([name]):
        if (
            not directory.resolve().is_relative_to(root)
            or directory.resolve() != directory.parent.resolve() / directory.name
        ):
            msg = f"Cannot update provenance outside the installed distribution directory for {name}."
            raise PipxError(msg)
        try:
            matched |= _restore_archive_record(directory, original_spec, url, fragment)
        except (OSError, ValueError, csv.Error) as error:
            msg = f"Cannot restore the original package source for {name}."
            raise PipxError(msg) from error

    return matched


def _restore_archive_record(directory: Path, spec: str, url: str, fragment: str) -> bool:
    direct: Final[Path] = directory / "direct_url.json"
    if not direct.exists():
        return False
    data = json.loads(_read_metadata(direct))
    if not isinstance(data, dict) or not isinstance(archive := data.get("archive_info"), dict):
        return False
    # uv retains a local wheel's hash fragment and omits the verified digest for a remote wheel.
    digest: Final[str] = fragment.removeprefix("sha256=")
    retains_digest = (
        data.get("url") == f"{url}#{fragment}"
        or archive.get("hash") == fragment
        or (isinstance(hashes := archive.get("hashes"), dict) and hashes.get("sha256") == digest)
    )
    if data.get("url") not in {url, f"{url}#{fragment}"} or not (
        retains_digest or (not archive and urlsplit(url).scheme in {"http", "https"})
    ):
        return False
    original = _original_url(spec)
    if original == url and retains_digest:
        return True
    record: Final[Path] = directory / "RECORD"
    relative: Final[str] = f"{directory.name}/{direct.name}"
    previous_record: Final[str] = _read_metadata(record)
    rows: Final[list[list[str]]] = [
        row for row in csv.reader(io.StringIO(previous_record), strict=True) if not row or row[0] != relative
    ]
    content = None
    if original is not None:
        archive_hash = {"hash": f"sha256={digest}", "hashes": {"sha256": digest}}
        content = json.dumps({"archive_info": archive_hash, "url": original}).encode("utf-8")
        checksum = base64.urlsafe_b64encode(hashlib.sha256(content).digest()).rstrip(b"=").decode("ascii")
        rows.append([relative, f"sha256={checksum}", str(len(content))])
    output = io.StringIO(newline="")
    csv.writer(output).writerows(rows)
    with uninterrupted():
        _replace_metadata(record, output.getvalue().encode("utf-8"))
        try:
            if content is None:
                direct.unlink()
            else:
                _replace_metadata(direct, content)
        except OSError:
            _replace_metadata(record, previous_record.encode("utf-8"))
            raise
    return True


def _read_metadata(path: Path) -> str:
    if not stat.S_ISREG(path.lstat().st_mode):
        msg = f"{path.name} is not a regular metadata file."
        raise PipxError(msg)
    with path.open(encoding="utf-8", newline="") as stream:
        return stream.read()


def _original_url(spec: str) -> str | None:
    if valid_pypi_name(spec) is not None:
        return None
    source: Final[str] = source_without_extras(spec)
    try:
        url = Requirement(source).url or source
    except InvalidRequirement:
        url = source
    if Path(url).is_absolute():
        url = Path(url).as_uri()
    if has_url_credentials(url):
        msg = "Use a wheel URL without embedded credentials to record its source."
        raise PipxError(msg)
    return urldefrag(url).url


def _replace_metadata(path: Path, content: bytes) -> None:
    # Installer metadata can be hard-linked to a cache. Replacing its directory entry keeps the cache intact.
    descriptor, filename = mkstemp(dir=path.parent)
    temporary: Final[Path] = Path(filename)
    try:
        with os.fdopen(descriptor, "wb") as stream:
            stream.write(content)
        temporary.chmod(stat.S_IMODE(path.lstat().st_mode))
        temporary.replace(path)
    finally:
        temporary.unlink(missing_ok=True)


_SHA256: Final[re.Pattern[str]] = re.compile(r"sha256=[a-fA-F0-9]{64}")


__all__ = [
    "restore_replay_provenance",
]
