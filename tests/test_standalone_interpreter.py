from __future__ import annotations

import contextlib
import datetime as dt
import email.message
import errno
import hashlib
import http.client
import io
import json
import ntpath
import operator
import os
import shutil
import stat
import subprocess
import sys
import tarfile
import urllib.error
import warnings
from concurrent.futures import Future, ThreadPoolExecutor
from dataclasses import replace
from functools import partial
from http import HTTPStatus
from pathlib import Path
from typing import TYPE_CHECKING, Final

import pytest

from harness import SKIP_IF_WINDOWS, run_pipx_cli, write_wheel
from package_info import PKG
from pipx import constants, standalone_python
from pipx.commands.reinstall import ReinstallData
from pipx.constants import ExitCode
from pipx.paths import CTX
from pipx.pipx_metadata_file import PIPX_INFO_FILENAME, PipxMetadata
from pipx.result import OperationError, OperationResult, OutputLevel, OutputMessage, OutputStream
from pipx.util import PipxError
from pipx.venv import Venv

if TYPE_CHECKING:
    from collections.abc import Callable, Iterable, Iterator
    from urllib.request import Request

    from pytest_mock import MockerFixture, MockType
    from pytest_subprocess import FakeProcess

_TARGET_PYTHON_VERSION: Final[str] = f"{sys.version_info.major}.{sys.version_info.minor}"
_STANDALONE_EXECUTABLE: Final[tuple[str, ...]] = ("python.exe",) if constants.WINDOWS else ("bin", "python3")
_DARWIN_LINK: Final[str] = "https://example.invalid/cpython-3.99.0-aarch64-apple-darwin-install_only.tar.gz"


@pytest.mark.usefixtures("pipx_temp_env")
def test_legacy_standalone_python_index_is_refreshed(monkeypatch: pytest.MonkeyPatch) -> None:
    legacy_link: Final[str] = (
        "https://github.com/astral-sh/python-build-standalone/releases/download/"
        "20250818/cpython-3.13.7%2B20250818-x86_64-unknown-linux-gnu-install_only.tar.gz"
    )
    digest: Final[str] = f"sha256:{'0' * 64}"
    current_releases: Final[list[tuple[str, str]]] = [(legacy_link, digest)]
    (cache_dir := standalone_python.CTX.standalone_python_cachedir).mkdir(parents=True)
    (index_file := cache_dir / "index.json").write_text(
        json.dumps({
            "fetched": dt.datetime.now(tz=dt.UTC).timestamp(),
            "releases": [legacy_link],
        })
    )
    monkeypatch.setattr(standalone_python, "get_latest_python_releases", lambda: current_releases)

    assert (
        standalone_python.get_or_update_index()["releases"],
        json.loads(index_file.read_text())["releases"],
    ) == (current_releases, [[legacy_link, digest]])


@pytest.mark.parametrize(
    "corrupt_content",
    [
        pytest.param("", id="empty"),
        pytest.param("not valid json", id="invalid-json"),
        pytest.param('{"fetched": "not-a-timestamp", "releases": []}', id="invalid-fetched-type"),
        pytest.param('{"fetched": 1e30, "releases": []}', id="overflow-timestamp"),
        pytest.param('{"fetched": 1000.0, "releases": "not-a-list"}', id="invalid-releases-type"),
        pytest.param('{"fetched": 1000.0, "releases": [["only-link"]]}', id="missing-digest"),
        pytest.param("[]", id="json-array"),
    ],
)
def test_corrupt_standalone_python_index_is_refreshed(
    cached_index: tuple[Path, list[tuple[str, str]]], corrupt_content: str
) -> None:
    index_file: Final[Path] = cached_index[0]
    index_file.write_text(corrupt_content, encoding="utf-8")

    assert (
        standalone_python.get_or_update_index()["releases"],
        json.loads(index_file.read_text(encoding="utf-8"))["releases"],
    ) == (cached_index[1], [[_DARWIN_LINK, f"sha256:{'0' * 64}"]])


def test_directory_at_standalone_python_index_is_refreshed(cached_index: tuple[Path, list[tuple[str, str]]]) -> None:
    index_file: Final[Path] = cached_index[0]
    index_file.mkdir()

    assert (
        standalone_python.get_or_update_index()["releases"],
        json.loads(index_file.read_text(encoding="utf-8"))["releases"],
    ) == (cached_index[1], [[_DARWIN_LINK, f"sha256:{'0' * 64}"]])


def test_invalid_encoding_standalone_python_index_is_refreshed(
    cached_index: tuple[Path, list[tuple[str, str]]],
) -> None:
    cached_index[0].write_bytes(b"\xff")

    assert standalone_python.get_or_update_index()["releases"] == cached_index[1]


def test_unreadable_standalone_python_index_is_refreshed(
    cached_index: tuple[Path, list[tuple[str, str]]], mocker: MockerFixture
) -> None:
    cached_index[0].write_text("{}", encoding="utf-8")
    mocker.patch.object(Path, "read_text", autospec=True, side_effect=PermissionError)

    assert standalone_python.get_or_update_index()["releases"] == cached_index[1]


@pytest.fixture
def cached_index(
    pipx_temp_env: None,  # ruff:ignore[unused-function-argument]  # the cache path belongs to the isolated home
    mocker: MockerFixture,
) -> tuple[Path, list[tuple[str, str]]]:
    (cache_dir := standalone_python.CTX.standalone_python_cachedir).mkdir(parents=True, exist_ok=True)
    releases: Final[list[tuple[str, str]]] = [(_DARWIN_LINK, f"sha256:{'0' * 64}")]
    mocker.patch.object(standalone_python, "get_latest_python_releases", autospec=True, return_value=releases)
    return cache_dir / "index.json", releases


@pytest.mark.usefixtures("pipx_temp_env")
def test_valid_fresh_standalone_python_index_is_reused(mocker: MockerFixture) -> None:
    (cache_dir := standalone_python.CTX.standalone_python_cachedir).mkdir(parents=True, exist_ok=True)
    (cache_dir / "index.json").write_text(
        json.dumps({
            "fetched": dt.datetime.now(tz=dt.UTC).timestamp(),
            "releases": [(_DARWIN_LINK, f"sha256:{'1' * 64}")],
        }),
        encoding="utf-8",
    )
    fetch: Final[MockType] = mocker.patch.object(standalone_python, "get_latest_python_releases", autospec=True)

    assert standalone_python.get_or_update_index()["releases"] == [[_DARWIN_LINK, f"sha256:{'1' * 64}"]]
    fetch.assert_not_called()


@pytest.mark.usefixtures("pipx_temp_env", "mocked_github_api")
def test_download_standalone_python_sets_tar_filter() -> None:
    with warnings.catch_warnings(record=True) as caught_warnings:
        warnings.simplefilter("always")
        python_path: Final[str] = standalone_python.download_python_build_standalone(_TARGET_PYTHON_VERSION)

    assert (
        Path(python_path).is_file(),
        [warning for warning in caught_warnings if "filter extracted tar archives" in str(warning.message)],
    ) == (True, [])


@pytest.mark.usefixtures("pipx_temp_env", "mocked_github_api")
def test_download_standalone_python_supports_early_python_311(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # Python 3.11.0-3.11.3 lack tarfile's data filter, so pipx validates members and extracts them by hand
    monkeypatch.delattr(tarfile, "data_filter")

    python_path: Final[str] = standalone_python.download_python_build_standalone(_TARGET_PYTHON_VERSION)

    assert Path(python_path).is_file()


@SKIP_IF_WINDOWS
@pytest.mark.parametrize(
    ("archive_mode", "expected_mode"),
    [pytest.param(0o777, 0o755, id="executable"), pytest.param(0o076, 0o644, id="non-executable")],
)
@pytest.mark.usefixtures("pipx_temp_env")
def test_early_python_311_applies_data_filter_file_permissions(
    monkeypatch: pytest.MonkeyPatch,
    published_darwin_release: tuple[Path, Callable[[bytes], MockType]],
    archive_mode: int,
    expected_mode: int,
) -> None:
    monkeypatch.delattr(tarfile, "data_filter", raising=False)
    archive: Final[io.BytesIO] = io.BytesIO()
    with tarfile.open(fileobj=archive, mode="w:gz") as python_tar:
        member: Final[tarfile.TarInfo] = tarfile.TarInfo("python/bin/python3")
        member.mode = archive_mode
        python_tar.addfile(member, io.BytesIO())
    published_darwin_release[1](archive.getvalue())

    interpreter: Final[Path] = Path(standalone_python.download_python_build_standalone("3.99"))

    assert stat.S_IMODE(interpreter.stat().st_mode) == expected_mode


@pytest.mark.parametrize(
    "unsafe",
    [
        pytest.param(("../outside", tarfile.REGTYPE, ""), id="path-traversal"),
        pytest.param(("python/escape", tarfile.SYMTYPE, "../../../../etc/passwd"), id="escaping-symlink"),
        pytest.param((".", tarfile.REGTYPE, ""), id="dot-regular-file"),
        pytest.param(("./", tarfile.SYMTYPE, "download"), id="dot-symlink"),
    ],
)
@pytest.mark.usefixtures("pipx_temp_env")
def test_early_python_311_rejects_unsafe_archive(
    monkeypatch: pytest.MonkeyPatch,
    published_darwin_release: tuple[Path, Callable[[bytes], MockType]],
    unsafe: tuple[str, bytes, str],
) -> None:
    monkeypatch.delattr(tarfile, "data_filter", raising=False)
    archive: Final[io.BytesIO] = io.BytesIO()
    with tarfile.open(fileobj=archive, mode="w:gz") as python_tar:
        python_tar.addfile(tarfile.TarInfo("python/bin/python3"), io.BytesIO())
        _add_links(python_tar, [unsafe])
    published_darwin_release[1](archive.getvalue())

    with pytest.raises(standalone_python.PipxError, match="outside"):
        standalone_python.download_python_build_standalone("3.99")


def _add_links(python_tar: tarfile.TarFile, links: Iterable[tuple[str, bytes, str]]) -> None:
    for name, kind, linkname in links:
        member = tarfile.TarInfo(name)
        member.type, member.linkname = kind, linkname
        python_tar.addfile(member)


@pytest.fixture
def published_darwin_release(mocker: MockerFixture) -> tuple[Path, Callable[[bytes], MockType]]:
    mocker.patch.object(standalone_python.platform, "system", return_value="Darwin", autospec=True)
    mocker.patch.object(standalone_python.platform, "machine", return_value="arm64", autospec=True)
    (cache_dir := standalone_python.CTX.standalone_python_cachedir).mkdir(parents=True, exist_ok=True)

    def publish(archive_bytes: bytes) -> MockType:
        (cache_dir / "index.json").write_text(
            json.dumps({
                "fetched": dt.datetime.now(tz=dt.UTC).timestamp(),
                "releases": [[_DARWIN_LINK, f"sha256:{hashlib.sha256(archive_bytes).hexdigest()}"]],
            })
        )
        return mocker.patch.object(standalone_python, "urlopen", return_value=io.BytesIO(archive_bytes), autospec=True)

    return cache_dir, publish


_DEEP_DIR: Final[str] = f"python/{'/'.join(['d'] * 12)}"
_CLIMB_TO_FILESYSTEM_ROOT: Final[str] = "/".join([".."] * 12)
_SHORTCUTS: Final[str] = "abcdefghijklmnop"
_UNFOLLOWABLE_LINK: Final[str] = f"{'/'.join(_SHORTCUTS)}/{'q' * 254}"


def _links_too_long_to_follow() -> list[tuple[str, bytes, str]]:
    # one-letter links keep the names short enough for the kernel, but resolved they exceed PATH_MAX, so a lenient
    # realpath cannot stat the last two links and takes them for plain directories
    links: Final[list[tuple[str, bytes, str]]] = []
    for depth, shortcut in enumerate(_SHORTCUTS):
        parent = f"{'d' * 247}/" * depth
        links.extend([
            (f"{parent}{'d' * 247}", tarfile.DIRTYPE, ""),
            (f"{parent}{shortcut}", tarfile.SYMTYPE, "d" * 247),
        ])
    return [
        *links,
        (_UNFOLLOWABLE_LINK, tarfile.SYMTYPE, "/".join([".."] * len(_SHORTCUTS))),
        (f"{_UNFOLLOWABLE_LINK}/out", tarfile.SYMTYPE, _CLIMB_TO_FILESYSTEM_ROOT),
    ]


@SKIP_IF_WINDOWS
@pytest.mark.parametrize(
    ("links", "way_out"),
    [
        pytest.param([], f"{_DEEP_DIR}/up/{_CLIMB_TO_FILESYSTEM_ROOT}", id="name-through-link"),
        pytest.param(
            [("python/out", tarfile.SYMTYPE, f"{'d/' * 12}up/{_CLIMB_TO_FILESYSTEM_ROOT}")],
            "python/out",
            id="link-through-link",
        ),
        pytest.param([("python/out", tarfile.LNKTYPE, f"{_DEEP_DIR}/up")], "python/out", id="hard-link-moves-link"),
        pytest.param(_links_too_long_to_follow(), f"{_UNFOLLOWABLE_LINK}/out", id="links-too-long-to-follow"),
    ],
)
@pytest.mark.usefixtures("pipx_temp_env")
def test_early_python_311_stays_inside_through_archive_links(
    monkeypatch: pytest.MonkeyPatch,
    published_darwin_release: tuple[Path, Callable[[bytes], MockType]],
    tmp_path: Path,
    links: list[tuple[str, bytes, str]],
    way_out: str,
) -> None:
    # the data filter's stand-in must follow the links unpacked before a member
    monkeypatch.delattr(tarfile, "data_filter")
    victim: Final[Path] = tmp_path / "victim"
    archive: Final[io.BytesIO] = io.BytesIO()
    with tarfile.open(fileobj=archive, mode="w:gz") as python_tar:
        python_tar.addfile(tarfile.TarInfo("python/bin/python3"), io.BytesIO())
        # on its own this link is fine, it points at the download directory
        _add_links(python_tar, [(f"{_DEEP_DIR}/up", tarfile.SYMTYPE, "/".join([".."] * 13)), *links])
        python_tar.addfile(tarfile.TarInfo(f"{way_out}{victim}"), io.BytesIO())
    published_darwin_release[1](archive.getvalue())

    with contextlib.suppress(standalone_python.PipxError):
        standalone_python.download_python_build_standalone("3.99")

    assert not victim.exists()


@SKIP_IF_WINDOWS
@pytest.mark.usefixtures("pipx_temp_env")
def test_early_python_311_keeps_links_inside_archive(
    monkeypatch: pytest.MonkeyPatch,
    published_darwin_release: tuple[Path, Callable[[bytes], MockType]],
) -> None:
    monkeypatch.delattr(tarfile, "data_filter")
    archive: Final[io.BytesIO] = io.BytesIO()
    with tarfile.open(fileobj=archive, mode="w:gz") as python_tar:
        python_tar.addfile(tarfile.TarInfo("python/bin/python3.99"), io.BytesIO())
        _add_links(
            python_tar,
            [
                ("python/bin/python3", tarfile.SYMTYPE, "python3.99"),
                ("python/bin/python", tarfile.SYMTYPE, "../bin/python3"),
                ("python/lib/python3.99", tarfile.LNKTYPE, "python/bin/python3.99"),
            ],
        )
    published_darwin_release[1](archive.getvalue())

    python_path: Final[Path] = Path(standalone_python.download_python_build_standalone("3.99"))

    assert (
        python_path.is_symlink(),
        python_path.resolve().name,
        (python_path.parent / "python").resolve(),
        (python_path.parents[1] / "lib" / "python3.99").stat().st_nlink,
    ) == (True, "python3.99", python_path.resolve(), 2)


@SKIP_IF_WINDOWS
@pytest.mark.usefixtures("pipx_temp_env")
def test_standalone_python_keeps_hard_links_with_temp_dir_on_another_filesystem(
    mocker: MockerFixture,
    published_darwin_release: tuple[Path, Callable[[bytes], MockType]],
) -> None:
    cache_dir, publish = published_darwin_release
    real_rename = os.rename

    def rename_within_cache_dir(source: str | Path, target: str | Path) -> None:
        if not Path(source).is_relative_to(cache_dir):
            raise OSError(errno.EXDEV, os.strerror(errno.EXDEV))
        real_rename(source, target)

    # like a tmpfs /tmp or another btrfs subvolume, renames from outside the pipx home fail so shutil.move copies
    mocker.patch.object(os, "rename", side_effect=rename_within_cache_dir, autospec=True)
    mocker.patch.object(os, "replace", side_effect=rename_within_cache_dir, autospec=True)
    archive: Final[io.BytesIO] = io.BytesIO()
    with tarfile.open(fileobj=archive, mode="w:gz") as python_tar:
        python_tar.addfile(tarfile.TarInfo("python/bin/python3"), io.BytesIO())
        _add_links(python_tar, [("python/bin/python3.99", tarfile.LNKTYPE, "python/bin/python3")])
    publish(archive.getvalue())

    assert Path(standalone_python.download_python_build_standalone("3.99")).stat().st_nlink == 2


@pytest.mark.usefixtures("pipx_temp_env")
def test_standalone_python_failed_fetch_leaves_no_staging_dir(
    published_darwin_release: tuple[Path, Callable[[bytes], MockType]],
) -> None:
    cache_dir, publish = published_darwin_release
    (stale := cache_dir / ".3.99.incoming" / "download").mkdir(parents=True)
    publish(b"not a gzip archive")

    with pytest.raises(standalone_python.PipxError, match="Unable to unpack"):
        standalone_python.download_python_build_standalone("3.99")

    assert not stale.parent.exists()


@pytest.mark.usefixtures("pipx_temp_env")
def test_standalone_python_upgrade_keeps_old_build_when_unpack_fails(
    published_darwin_release: tuple[Path, Callable[[bytes], MockType]],
) -> None:
    cache_dir, publish = published_darwin_release
    (install_dir := cache_dir / "3.99").joinpath("bin").mkdir(parents=True)
    (install_dir / "bin" / "python3").write_text("old", encoding="utf-8")
    (install_dir / "keepme").write_text("v1", encoding="utf-8")
    publish(b"not a gzip archive")

    with pytest.raises(standalone_python.PipxError, match="Unable to unpack"):
        standalone_python.download_python_build_standalone("3.99", override=True)

    assert ((install_dir / "keepme").read_text(encoding="utf-8"), (install_dir / "bin" / "python3").read_text()) == (
        "v1",
        "old",
    )


@pytest.mark.usefixtures("pipx_temp_env")
def test_standalone_python_upgrade_replaces_existing_build(
    published_darwin_release: tuple[Path, Callable[[bytes], MockType]],
) -> None:
    cache_dir, publish = published_darwin_release
    (install_dir := cache_dir / "3.99").mkdir(parents=True)
    (stale := install_dir / "stale").write_text("old", encoding="utf-8")
    publish(_python_archive_bytes())

    python_path: Final[str] = standalone_python.download_python_build_standalone("3.99", override=True)

    assert (Path(python_path).is_file(), stale.exists()) == (True, False)


def _python_archive_bytes() -> bytes:
    archive: Final[io.BytesIO] = io.BytesIO()
    with tarfile.open(fileobj=archive, mode="w:gz") as python_tar:
        for name in ("python/bin/python3", "python/python.exe"):
            python_tar.addfile(tarfile.TarInfo(name), io.BytesIO())
    return archive.getvalue()


@pytest.mark.usefixtures("pipx_temp_env")
def test_standalone_python_upgrade_clears_backup_left_by_crashed_upgrade(
    published_darwin_release: tuple[Path, Callable[[bytes], MockType]],
) -> None:
    cache_dir, publish = published_darwin_release
    (cache_dir / "3.99").mkdir(parents=True)
    (leftover := cache_dir / ".3.99.previous").mkdir()
    (leftover / "stale").write_text("old", encoding="utf-8")
    publish(_python_archive_bytes())

    python_path: Final[str] = standalone_python.download_python_build_standalone("3.99", override=True)

    assert (Path(python_path).is_file(), leftover.exists()) == (True, False)


@pytest.mark.usefixtures("pipx_temp_env")
def test_standalone_python_upgrade_restores_backup_when_swap_fails(
    published_darwin_release: tuple[Path, Callable[[bytes], MockType]],
    mocker: MockerFixture,
) -> None:
    cache_dir, publish = published_darwin_release
    (install_dir := cache_dir / "3.99").joinpath("bin").mkdir(parents=True)
    (install_dir / "keepme").write_text("v1", encoding="utf-8")
    publish(_python_archive_bytes())
    real_replace = Path.replace
    failed: Final[list[bool]] = []

    def replace(self: Path, target: Path) -> Path:
        if target == install_dir and not failed:
            failed.append(True)
            msg = "swap failed"
            raise OSError(msg)
        return real_replace(self, target)

    mocker.patch.object(Path, "replace", autospec=True, side_effect=replace)

    with pytest.raises(OSError, match="swap failed"):
        standalone_python.download_python_build_standalone("3.99", override=True)

    assert (install_dir / "keepme").read_text(encoding="utf-8") == "v1"


@pytest.mark.usefixtures("pipx_temp_env")
def test_standalone_python_concurrent_fetch_waits_and_reuses_build(
    published_darwin_release: tuple[Path, Callable[[bytes], MockType]],
    mocker: MockerFixture,
) -> None:
    published_darwin_release[1](_python_archive_bytes())
    real_replace = os.replace
    concurrent: Final[list[Future[str]]] = []

    def swap_into_place(source: str | Path, destination: str | Path) -> None:
        # start the second fetch while the first one is swapping its build into place
        if not concurrent:
            concurrent.append(executor.submit(standalone_python.download_python_build_standalone, "3.99"))
            with pytest.raises(TimeoutError):
                concurrent[0].result(timeout=0.2)
        real_replace(source, destination)

    swaps: Final[MockType] = mocker.patch.object(os, "replace", side_effect=swap_into_place, autospec=True)

    with ThreadPoolExecutor(max_workers=1) as executor:
        python_path: Final[str] = standalone_python.download_python_build_standalone("3.99")

    assert (concurrent[0].result(), swaps.call_count, Path(python_path).is_file()) == (python_path, 1, True)


@pytest.mark.usefixtures("pipx_temp_env")
def test_standalone_python_download_retries_transient_http_error(
    published_darwin_release: tuple[Path, Callable[[bytes], MockType]],
    mocker: MockerFixture,
    http_error: Callable[[int], urllib.error.HTTPError],
) -> None:
    archive_bytes: Final[bytes] = _python_archive_bytes()
    urlopen: Final[MockType] = published_darwin_release[1](archive_bytes)
    urlopen.side_effect = [http_error(503), io.BytesIO(archive_bytes)]
    sleep: Final[MockType] = mocker.patch.object(standalone_python, "sleep", autospec=True)

    python_path: Final[str] = standalone_python.download_python_build_standalone("3.99")

    assert (Path(python_path).is_file(), sleep.call_count) == (True, 1)


@pytest.fixture
def http_error() -> Iterator[Callable[[int], urllib.error.HTTPError]]:
    errors: Final[list[urllib.error.HTTPError]] = []

    def make(code: int) -> urllib.error.HTTPError:
        error = urllib.error.HTTPError("https://example.invalid", code, "boom", email.message.Message(), None)
        errors.append(error)
        return error

    yield make
    # urllib hands a synthetic HTTPError an unclosed body, which warns once the object is collected
    for error in errors:
        error.close()


@pytest.mark.parametrize(
    ("code", "sleeps"),
    [
        pytest.param(404, 0, id="missing-build-not-retried"),
        pytest.param(500, 2, id="server-error-retried-until-giving-up"),
    ],
)
@pytest.mark.usefixtures("pipx_temp_env")
def test_standalone_python_download_fails_on_http_error(  # pytest injects fixtures by name
    published_darwin_release: tuple[Path, Callable[[bytes], MockType]],
    mocker: MockerFixture,
    http_error: Callable[[int], urllib.error.HTTPError],
    code: int,
    sleeps: int,
) -> None:
    urlopen: Final[MockType] = published_darwin_release[1](_python_archive_bytes())
    urlopen.side_effect = http_error(code)
    sleep: Final[MockType] = mocker.patch.object(standalone_python, "sleep", autospec=True)

    with pytest.raises(standalone_python.PipxError, match="Unable to download"):
        standalone_python.download_python_build_standalone("3.99")

    assert sleep.call_count == sleeps


@pytest.mark.usefixtures("pipx_temp_env")
def test_standalone_python_download_resumes_after_disconnect(
    published_darwin_release: tuple[Path, Callable[[bytes], MockType]],
    mocker: MockerFixture,
) -> None:
    archive_bytes: Final[bytes] = _python_archive_bytes()
    urlopen: Final[MockType] = published_darwin_release[1](archive_bytes)
    urlopen.side_effect = [
        _interrupted_response(mocker, archive_bytes[:10]),
        _range_response(mocker, HTTPStatus.PARTIAL_CONTENT, archive_bytes[10:]),
    ]
    sleep: Final[MockType] = mocker.patch.object(standalone_python, "sleep", autospec=True)

    python_path: Final[str] = standalone_python.download_python_build_standalone("3.99")

    first_request, second_request = (call.args[0] for call in urlopen.call_args_list)
    assert (
        Path(python_path).is_file(),
        sleep.call_count,
        first_request.get_header("Range"),
        second_request.get_header("Range"),
    ) == (True, 1, None, "bytes=10-")


def _interrupted_response(mocker: MockerFixture, chunk: bytes) -> MockType:
    return mocker.MagicMock(**{
        "__enter__.return_value.read.side_effect": [chunk, http.client.RemoteDisconnected("closed")]
    })


def _range_response(mocker: MockerFixture, status: HTTPStatus, body: bytes) -> MockType:
    return mocker.MagicMock(**{
        "__enter__.return_value.status": status,
        "__enter__.return_value.read.side_effect": [body, b""],
        "__enter__.return_value.length": 0,
    })


@pytest.mark.usefixtures("pipx_temp_env")
def test_standalone_python_download_resumes_after_body_cut_short(
    published_darwin_release: tuple[Path, Callable[[bytes], MockType]],
    mocker: MockerFixture,
) -> None:
    archive_bytes: Final[bytes] = _python_archive_bytes()
    urlopen: Final[MockType] = published_darwin_release[1](archive_bytes)
    urlopen.side_effect = [
        # a body cut short of its Content-Length ends with b"" instead of raising, and keeps the missing count in length
        mocker.MagicMock(**{
            "__enter__.return_value.status": HTTPStatus.OK,
            "__enter__.return_value.read.side_effect": [archive_bytes[:10], b""],
            "__enter__.return_value.length": len(archive_bytes) - 10,
        }),
        _range_response(mocker, HTTPStatus.PARTIAL_CONTENT, archive_bytes[10:]),
    ]
    sleep: Final[MockType] = mocker.patch.object(standalone_python, "sleep", autospec=True)

    python_path: Final[str] = standalone_python.download_python_build_standalone("3.99")

    second_request: Final[Request] = urlopen.call_args_list[1].args[0]
    assert (Path(python_path).is_file(), sleep.call_count, second_request.get_header("Range")) == (True, 1, "bytes=10-")


@pytest.mark.usefixtures("pipx_temp_env")
def test_standalone_python_download_restarts_when_range_ignored(
    published_darwin_release: tuple[Path, Callable[[bytes], MockType]],
    mocker: MockerFixture,
) -> None:
    archive_bytes: Final[bytes] = _python_archive_bytes()
    urlopen: Final[MockType] = published_darwin_release[1](archive_bytes)
    urlopen.side_effect = [
        _interrupted_response(mocker, archive_bytes[:10]),
        _range_response(mocker, HTTPStatus.OK, archive_bytes),
    ]
    sleep: Final[MockType] = mocker.patch.object(standalone_python, "sleep", autospec=True)

    python_path: Final[str] = standalone_python.download_python_build_standalone("3.99")

    assert (Path(python_path).is_file(), sleep.call_count) == (True, 1)


def test_get_latest_python_releases_retries_transient_http_error(
    mocker: MockerFixture, http_error: Callable[[int], urllib.error.HTTPError]
) -> None:
    release: Final[dict[str, str]] = {
        "browser_download_url": "https://example.invalid/x.tar.gz",
        "digest": f"sha256:{'0' * 64}",
    }
    mocker.patch.object(
        standalone_python,
        "urlopen",
        side_effect=[http_error(503), io.StringIO(json.dumps({"assets": [release]}))],
        autospec=True,
    )
    sleep: Final[MockType] = mocker.patch.object(standalone_python, "sleep", autospec=True)

    releases: Final[list[tuple[str, str]]] = standalone_python.get_latest_python_releases()

    assert (releases, sleep.call_count) == ([(release["browser_download_url"], release["digest"])], 1)


@pytest.mark.parametrize(
    ("code", "sleeps"),
    [
        pytest.param(404, 0, id="missing-release-not-retried"),
        pytest.param(500, 2, id="server-error-retried-until-giving-up"),
    ],
)
def test_get_latest_python_releases_fails_on_http_error(
    mocker: MockerFixture, http_error: Callable[[int], urllib.error.HTTPError], code: int, sleeps: int
) -> None:
    mocker.patch.object(standalone_python, "urlopen", side_effect=http_error(code), autospec=True)
    sleep: Final[MockType] = mocker.patch.object(standalone_python, "sleep", autospec=True)

    with pytest.raises(standalone_python.PipxError, match="Unable to fetch"):
        standalone_python.get_latest_python_releases()

    assert sleep.call_count == sleeps


@pytest.mark.usefixtures("pipx_temp_env", "published_darwin_release")
def test_fetch_python_reports_release_lookup_failure(
    mocker: MockerFixture, http_error: Callable[[int], urllib.error.HTTPError], capsys: pytest.CaptureFixture[str]
) -> None:
    mocker.patch.object(standalone_python, "urlopen", side_effect=http_error(403), autospec=True)

    assert run_pipx_cli(["reinstall-all", "--python", "3.14", "--fetch-python=always"]) == 1
    assert "Unable to fetch python-build-standalone release data" in capsys.readouterr().err


def test_get_latest_python_releases_sets_request_timeout(mocker: MockerFixture) -> None:
    urlopen: Final[MockType] = mocker.patch.object(
        standalone_python,
        "urlopen",
        return_value=io.StringIO(json.dumps({"assets": []})),
        autospec=True,
    )

    assert standalone_python.get_latest_python_releases() == []
    urlopen.assert_called_once_with(standalone_python.GITHUB_API_URL, timeout=30)


@pytest.mark.usefixtures("pipx_temp_env")
def test_download_standalone_python_sets_request_timeout(
    published_darwin_release: tuple[Path, Callable[[bytes], MockType]],
) -> None:
    urlopen: Final[MockType] = published_darwin_release[1](_python_archive_bytes())

    python_path: Final[str] = standalone_python.download_python_build_standalone("3.99")

    (request,), kwargs = urlopen.call_args
    assert (Path(python_path).is_file(), urlopen.call_count, request.full_url, kwargs) == (
        True,
        1,
        _DARWIN_LINK,
        {"timeout": 30},
    )


@pytest.mark.usefixtures("pipx_temp_env")
def test_download_standalone_python_rejects_unsafe_archive(
    published_darwin_release: tuple[Path, Callable[[bytes], MockType]],
) -> None:
    archive: Final[io.BytesIO] = io.BytesIO()
    with tarfile.open(fileobj=archive, mode="w:gz") as python_tar:
        for name, content in (("python/bin/python3", b""), ("../outside", b"unsafe")):
            member = tarfile.TarInfo(name)
            member.size = len(content)
            python_tar.addfile(member, io.BytesIO(content))
    published_darwin_release[1](archive.getvalue())

    with pytest.raises(standalone_python.PipxError, match="Unable to unpack"):
        standalone_python.download_python_build_standalone("3.99")


@pytest.mark.usefixtures("mocked_github_api")
def test_list_pythons_windows_arm64(
    mocker: MockerFixture,
) -> None:
    mocker.patch.object(standalone_python.platform, "system", return_value="Windows", autospec=True)
    mocker.patch.object(standalone_python.platform, "machine", return_value="ARM64", autospec=True)

    full_version: Final[str] = "{}.{}.{}".format(*sys.version_info[:3])
    assert standalone_python.list_pythons()[full_version][0].endswith("aarch64-pc-windows-msvc-install_only.tar.gz")


@pytest.mark.usefixtures("pipx_temp_env")
def test_list_no_standalone_interpreters(capsys: pytest.CaptureFixture[str]) -> None:
    assert not run_pipx_cli(["interpreter", "list"])

    out: Final[str] = capsys.readouterr().out
    assert ("Standalone interpreters" in out, len(out.splitlines())) == (True, 1)


@pytest.mark.usefixtures("pycowsay_on_fetched_python")
def test_list_used_standalone_interpreters(capsys: pytest.CaptureFixture[str]) -> None:
    assert not run_pipx_cli(["interpreter", "list"])

    out: Final[str] = capsys.readouterr().out
    assert (_TARGET_PYTHON_VERSION in out, "pycowsay" in out) == (True, True)


@pytest.mark.usefixtures("reverse_cache_order")
def test_list_standalone_interpreters_by_name(capsys: pytest.CaptureFixture[str]) -> None:
    assert not run_pipx_cli(["interpreter", "list"])

    assert capsys.readouterr().out.splitlines()[1:] == ["Python 3.10", "    Unused", "Python 3.9", "    Unused"]


@pytest.fixture
def reverse_cache_order(
    pipx_temp_env: None,  # ruff:ignore[unused-function-argument]  # create the builds in the temporary cache
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    cache: Final[Path] = CTX.standalone_python_cachedir
    (cache / "3.9").mkdir(parents=True)
    (cache / "3.10").mkdir()
    iterdir = Path.iterdir

    def list_entries(path: Path) -> Iterator[Path]:
        return iter(sorted(iterdir(path), reverse=True)) if path == cache else iterdir(path)

    monkeypatch.setattr(Path, "iterdir", list_entries)


@pytest.mark.usefixtures("reverse_cache_order")
def test_list_standalone_interpreters_by_name_json(capsys: pytest.CaptureFixture[str]) -> None:
    assert not run_pipx_cli(["interpreter", "list", "--output", "json"])

    assert [build["version"] for build in json.loads(capsys.readouterr().out)["data"]["interpreters"]] == [
        "3.10",
        "3.9",
    ]


@pytest.fixture
def pycowsay_on_fetched_python(
    pipx_temp_env: None,  # ruff:ignore[unused-function-argument]  # the temp env must be active while installing
    mocked_github_api: None,  # ruff:ignore[unused-function-argument]  # the fetched build comes from the canned index
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    which = shutil.which
    monkeypatch.setattr(shutil, "which", lambda name: None if name == _TARGET_PYTHON_VERSION else which(name))
    assert not run_pipx_cli([
        "install",
        "--fetch-python=missing",
        "--python",
        _TARGET_PYTHON_VERSION,
        PKG["pycowsay"]["spec"],
    ])
    capsys.readouterr()


@pytest.mark.usefixtures("pycowsay_on_fetched_python")
def test_list_unused_standalone_interpreters(capsys: pytest.CaptureFixture[str]) -> None:
    assert not run_pipx_cli(["uninstall", "pycowsay"])
    capsys.readouterr()
    assert not run_pipx_cli(["interpreter", "list"])

    out: Final[str] = capsys.readouterr().out
    assert (_TARGET_PYTHON_VERSION in out, "pycowsay" in out, "Unused" in out) == (True, False, True)


@pytest.mark.usefixtures("pycowsay_on_fetched_python")
def test_prune_keeps_used_standalone_interpreter(capsys: pytest.CaptureFixture[str]) -> None:
    assert not run_pipx_cli(["interpreter", "prune"])

    assert "Nothing to remove" in capsys.readouterr().out


@pytest.mark.usefixtures("pycowsay_on_fetched_python")
def test_prune_keeps_an_interpreter_needed_by_a_pending_reinstall() -> None:
    CTX.trash.mkdir(exist_ok=True)
    (CTX.venvs / "pycowsay").rename(CTX.trash / "pycowsay-d9fca04d-pipx-recovery")

    assert not run_pipx_cli(["interpreter", "prune"])

    assert (CTX.standalone_python_cachedir / _TARGET_PYTHON_VERSION).is_dir()


@pytest.mark.usefixtures("pycowsay_on_fetched_python")
def test_prune_removes_unused_standalone_interpreter(capsys: pytest.CaptureFixture[str]) -> None:
    assert not run_pipx_cli(["uninstall", "pycowsay"])
    capsys.readouterr()

    assert not run_pipx_cli(["interpreter", "prune"])

    out: Final[str] = capsys.readouterr().out
    assert ("Removed:" in out, f"- Python {_TARGET_PYTHON_VERSION}" in out) == (True, True)


@pytest.mark.usefixtures("pruned_unused_interpreter")
def test_list_after_prune_shows_no_standalone_interpreter(capsys: pytest.CaptureFixture[str]) -> None:
    assert not run_pipx_cli(["interpreter", "list"])

    out: Final[str] = capsys.readouterr().out
    assert ("Standalone interpreters" in out, len(out.splitlines())) == (True, 1)


@pytest.mark.parametrize(
    ("removable_builds", "status"),
    [pytest.param([], "error", id="total-failure"), pytest.param(["3.13"], "partial", id="partial-failure")],
)
def test_prune_reports_failed_removals(
    capsys: pytest.CaptureFixture[str], blocked_build: Path, removable_builds: list[str], status: str
) -> None:
    for name in removable_builds:
        (blocked_build.parent / name).mkdir()

    assert run_pipx_cli(["interpreter", "prune", "--output", "json"]) == 1

    assert json.loads(capsys.readouterr().out) == {
        "command": ["interpreter", "prune"],
        "data": {"interpreters": [], "removed": removable_builds, "upgraded": []},
        "errors": [
            {
                "code": "interpreter_prune_failed",
                "message": f"Failed to remove standalone interpreter {blocked_build}.",
                "environment": None,
                "package": None,
            },
        ],
        "exit_code": 1,
        "pipx_result_version": "1",
        "status": status,
    }
    assert [entry for entry in blocked_build.parent.iterdir() if entry.is_dir()] == [blocked_build]


def test_prune_reports_failure_in_text(capsys: pytest.CaptureFixture[str], blocked_build: Path) -> None:
    assert run_pipx_cli(["interpreter", "prune"]) == 1

    captured = capsys.readouterr()
    assert (captured.out, captured.err.splitlines()[-1:]) == (
        "",
        [f"Failed to remove standalone interpreter {blocked_build}."],
    )


@pytest.fixture
def blocked_build(block_directory: Callable[[Path], Path]) -> Path:
    return block_directory(CTX.standalone_python_cachedir / "3.12")


@pytest.mark.usefixtures("pipx_temp_env")
def test_prune_counts_build_moved_to_trash(capsys: pytest.CaptureFixture[str], mocker: MockerFixture) -> None:
    build = CTX.standalone_python_cachedir / "3.12"
    build.mkdir(parents=True)
    mocker.patch.object(shutil, "rmtree", autospec=True)

    assert not run_pipx_cli(["interpreter", "prune", "--output", "json"])

    result = json.loads(capsys.readouterr().out)
    assert (result["status"], result["errors"], result["data"]["removed"]) == ("success", [], [build.name])
    assert not build.exists()
    assert len(list(CTX.trash.glob(f"*.{build.name}"))) == 1


@pytest.fixture
def pruned_unused_interpreter(
    pycowsay_on_fetched_python: None,  # ruff:ignore[unused-function-argument]  # prune needs an interpreter to remove
    capsys: pytest.CaptureFixture[str],
) -> None:
    assert not run_pipx_cli(["uninstall", "pycowsay"])
    assert not run_pipx_cli(["interpreter", "prune"])
    capsys.readouterr()


@pytest.mark.usefixtures("pruned_unused_interpreter")
def test_prune_after_prune_has_nothing_to_remove(capsys: pytest.CaptureFixture[str]) -> None:
    assert not run_pipx_cli(["interpreter", "prune"])

    assert "Nothing to remove" in capsys.readouterr().out


@pytest.mark.usefixtures("pipx_temp_env")
def test_prune_keeps_standalone_interpreter_being_fetched(capsys: pytest.CaptureFixture[str]) -> None:
    (staging_dir := CTX.standalone_python_cachedir / ".3.99.incoming").mkdir(parents=True)

    assert not run_pipx_cli(["interpreter", "prune"])

    assert ("Nothing to remove" in capsys.readouterr().out, staging_dir.is_dir()) == (True, True)


@pytest.mark.usefixtures("pycowsay_on_fetched_python")
def test_upgrade_standalone_interpreter(
    monkeypatch: pytest.MonkeyPatch,
    standalone_python_index: Callable[[str], dict[str, float | list[tuple[str, str]]]],
    capsys: pytest.CaptureFixture[str],
) -> None:
    newer_index: Final[dict[str, float | list[tuple[str, str]]]] = standalone_python_index(
        f"{sys.version_info[0]}.{sys.version_info[1]}.{sys.version_info[2] + 1}"
    )
    monkeypatch.setattr(standalone_python, "get_or_update_index", lambda **_: newer_index)

    assert not run_pipx_cli(["interpreter", "upgrade"])

    out: Final[str] = capsys.readouterr().out
    assert ("Successfully upgraded the interpreter(s):" in out, "pycowsay" in out) == (True, True)


@pytest.mark.parametrize(
    "executable",
    [
        pytest.param(
            ("bin", "python3"), id="posix", marks=pytest.mark.skipif(constants.WINDOWS, reason="POSIX layout")
        ),
        pytest.param(
            ("python.exe",), id="windows", marks=pytest.mark.skipif(not constants.WINDOWS, reason="Windows layout")
        ),
    ],
)
@pytest.mark.usefixtures("pipx_temp_env", "mocked_github_api")
def test_upgrade_patch_pinned_standalone_interpreter_moves_venv_to_new_build(
    monkeypatch: pytest.MonkeyPatch,
    standalone_python_index: Callable[[str], dict[str, float | list[tuple[str, str]]]],
    executable: tuple[str, ...],
) -> None:
    assert not run_pipx_cli([
        "install",
        "--fetch-python=always",
        "--python",
        "{}.{}.{}".format(*sys.version_info[:3]),
        PKG["pycowsay"]["spec"],
    ])
    newer_index: Final[dict[str, float | list[tuple[str, str]]]] = standalone_python_index(
        f"{sys.version_info[0]}.{sys.version_info[1]}.{sys.version_info[2] + 1}"
    )
    monkeypatch.setattr(standalone_python, "get_or_update_index", lambda **_: newer_index)

    assert not run_pipx_cli(["interpreter", "upgrade"])

    interpreter_dir: Final[Path] = CTX.standalone_python_cachedir / _TARGET_PYTHON_VERSION
    expected: Final[Path] = interpreter_dir.joinpath(*executable)
    assert PipxMetadata(CTX.venvs / "pycowsay").source_interpreter == expected


@pytest.mark.parametrize(
    ("windows", "executable"),
    [pytest.param(False, ("bin", "python3"), id="posix"), pytest.param(True, ("python.exe",), id="windows")],
)
@pytest.mark.usefixtures("pipx_temp_env")
def test_upgrade_standalone_interpreters_reads_each_venv_once(
    mocker: MockerFixture,
    monkeypatch: pytest.MonkeyPatch,
    windows: bool,
    executable: tuple[str, ...],
) -> None:
    monkeypatch.setattr(constants, "WINDOWS", windows)
    for python_version in ("3.11", "3.12"):
        interpreter_python = (CTX.standalone_python_cachedir / python_version).joinpath(*executable)
        interpreter_python.parent.mkdir(parents=True)
        interpreter_python.touch()

        (venv_dir := CTX.venvs / f"demo-{python_version}").mkdir(parents=True)
        metadata = PipxMetadata(venv_dir, read=False)
        metadata.main_package = replace(
            metadata.main_package,
            package=venv_dir.name,
            package_or_url=venv_dir.name,
        )
        metadata.source_interpreter = interpreter_python
        metadata.write()

    def read_version(command: list[str], **_kwargs: object) -> subprocess.CompletedProcess[str]:
        python_version = Path(command[0]).relative_to(CTX.standalone_python_cachedir).parts[0]
        return subprocess.CompletedProcess(command, 0, stdout=f"Python {python_version}.0\n")

    mocker.patch.object(standalone_python, "list_pythons", return_value=["3.11.1", "3.12.1"], autospec=True)
    mocker.patch("pipx.commands.interpreter.subprocess.run", side_effect=read_version, autospec=True)
    download: Final[MockType] = mocker.patch.object(
        standalone_python, "download_python_build_standalone", autospec=True
    )
    reinstall: Final[MockType] = mocker.patch(
        "pipx.commands.interpreter.reinstall",
        autospec=True,
        return_value=OperationResult(command=("reinstall",), data=ReinstallData(environments=())),
    )
    metadata_read: Final[MockType] = mocker.spy(PipxMetadata, "read")

    assert not run_pipx_cli(["interpreter", "upgrade"])

    assert (download.call_count, reinstall.call_count, metadata_read.call_count) == (2, 2, 2)


@pytest.mark.usefixtures("pipx_temp_env", "mocked_github_api")
def test_upgrade_standalone_interpreter_nothing_to_upgrade(capsys: pytest.CaptureFixture[str]) -> None:
    assert not run_pipx_cli(["interpreter", "upgrade"])

    assert "Nothing to upgrade" in capsys.readouterr().out


@pytest.mark.parametrize(
    "corrupt_error",
    [
        pytest.param(FileNotFoundError("missing interpreter"), id="missing-executable"),
        pytest.param(subprocess.CalledProcessError(1, ["python", "--version"]), id="nonzero-exit"),
    ],
)
@pytest.mark.usefixtures("pipx_temp_env")
def test_upgrade_standalone_interpreter_skips_corrupt(
    mocker: MockerFixture,
    corrupt_error: OSError | subprocess.CalledProcessError,
) -> None:
    for name in ("corrupt", "valid"):
        (standalone_python.CTX.standalone_python_cachedir / name).mkdir(parents=True)

    def read_version(command: list[str], **_kwargs: object) -> subprocess.CompletedProcess[str]:
        if "corrupt" in command[0]:
            raise corrupt_error
        return subprocess.CompletedProcess(command, 0, stdout="Python 3.12.0\n")

    mocker.patch.object(standalone_python, "list_pythons", return_value=["not-a-version", "3.12.1"], autospec=True)
    mocker.patch("pipx.commands.interpreter.subprocess.run", side_effect=read_version, autospec=True)
    download: Final[MockType] = mocker.patch.object(
        standalone_python, "download_python_build_standalone", autospec=True
    )

    assert not run_pipx_cli(["interpreter", "upgrade"])
    download.assert_called_once_with("3.12", override=True)


@pytest.mark.parametrize("prerelease", ["3.16.0a1", "3.16.0b2", "3.16.0rc1"])
@pytest.mark.usefixtures("pipx_temp_env")
def test_list_pythons_skips_prerelease_builds(mocker: MockerFixture, prerelease: str) -> None:
    mocker.patch.object(standalone_python.platform, "system", return_value="Darwin", autospec=True)
    mocker.patch.object(standalone_python.platform, "machine", return_value="arm64", autospec=True)
    digest: Final[str] = f"sha256:{'0' * 64}"
    final_link: Final[str] = (
        "https://example.invalid/cpython-3.15.2%2B20261026-aarch64-apple-darwin-install_only.tar.gz"
    )
    (cache_dir := standalone_python.CTX.standalone_python_cachedir).mkdir(parents=True, exist_ok=True)
    (cache_dir / "index.json").write_text(
        json.dumps({
            "fetched": dt.datetime.now(tz=dt.UTC).timestamp(),
            "releases": [
                [
                    f"https://example.invalid/cpython-{prerelease}%2B20261026-aarch64-apple-darwin-install_only.tar.gz",
                    digest,
                ],
                [final_link, digest],
            ],
        })
    )

    assert standalone_python.list_pythons() == {"3.15.2": (final_link, digest)}


@pytest.fixture
def patch_pinned_standalone_envs(
    request: pytest.FixtureRequest,
    monkeypatch: pytest.MonkeyPatch,
    standalone_python_index: Callable[[str], dict[str, float | list[tuple[str, str]]]],
    capsys: pytest.CaptureFixture[str],
    tmp_path: Path,
) -> tuple[str, str]:
    cur_version: Final[str] = "{}.{}.{}".format(*sys.version_info[:3])
    for name in request.param:
        wheel = write_wheel(tmp_path / "wheels", name, "1.0")
        assert not run_pipx_cli(["install", "--fetch-python=always", "--python", cur_version, str(wheel)])
    assert not run_pipx_cli(["pin", "beta"])
    next_version: Final[str] = f"{sys.version_info[0]}.{sys.version_info[1]}.{sys.version_info[2] + 1}"
    newer_index: Final[dict[str, float | list[tuple[str, str]]]] = standalone_python_index(next_version)
    monkeypatch.setattr(standalone_python, "get_or_update_index", lambda **_: newer_index)
    capsys.readouterr()
    return cur_version, next_version


@pytest.mark.usefixtures("pipx_temp_env", "mocked_github_api")
@pytest.mark.parametrize(
    "patch_pinned_standalone_envs",
    [pytest.param(("alpha", "beta", "gamma"), id="three-envs")],
    indirect=True,
)
def test_upgrade_standalone_interpreter_continues_after_environment_failure(
    patch_pinned_standalone_envs: tuple[str, str],
    capsys: pytest.CaptureFixture[str],
) -> None:
    cur_version, next_version = patch_pinned_standalone_envs

    exit_code: Final[int] = run_pipx_cli(["interpreter", "upgrade", "--output", "json"])

    document = json.loads(capsys.readouterr().out)
    upgraded_python: Final[Path] = (CTX.standalone_python_cachedir / _TARGET_PYTHON_VERSION).joinpath(
        *_STANDALONE_EXECUTABLE
    )
    old_python: Final[Path] = (CTX.standalone_python_cachedir / cur_version).joinpath(*_STANDALONE_EXECUTABLE)
    upgraded = sorted(document["data"]["upgraded"], key=operator.itemgetter("environment"))
    assert (
        exit_code,
        document["command"],
        document["status"],
        document["exit_code"],
        upgraded,
        [(error["code"], error["environment"], error["package"]) for error in document["errors"]],
        "is pinned" in document["errors"][0]["message"],
        PipxMetadata(CTX.venvs / "alpha").source_interpreter,
        PipxMetadata(CTX.venvs / "beta").source_interpreter,
        PipxMetadata(CTX.venvs / "gamma").source_interpreter,
    ) == (
        1,
        ["interpreter", "upgrade"],
        "partial",
        1,
        [
            {"environment": "alpha", "old_version": cur_version, "new_version": next_version},
            {"environment": "gamma", "old_version": cur_version, "new_version": next_version},
        ],
        [("interpreter_upgrade_failed", "beta", None)],
        True,
        upgraded_python,
        old_python,
        upgraded_python,
    )


@pytest.mark.usefixtures("pipx_temp_env", "mocked_github_api")
@pytest.mark.parametrize(
    ("patch_pinned_standalone_envs", "has_alpha"),
    [
        pytest.param(("beta",), False, id="all-failed"),
        pytest.param(("alpha", "beta"), True, id="partial"),
    ],
    indirect=["patch_pinned_standalone_envs"],
)
def test_upgrade_standalone_interpreter_reports_failures_in_human_output(
    patch_pinned_standalone_envs: tuple[str, str],
    capsys: pytest.CaptureFixture[str],
    *,
    has_alpha: bool,
) -> None:
    del patch_pinned_standalone_envs

    exit_code: Final[int] = run_pipx_cli(["interpreter", "upgrade"])

    captured = capsys.readouterr()
    assert (
        exit_code,
        "Package beta is pinned" in " ".join(captured.err.split()),
        "Nothing to upgrade" in captured.out,
        "alpha:" in captured.out,
        "beta:" in captured.out,
    ) == (1, True, False, has_alpha, False)


@pytest.fixture
def three_standalone_envs(pipx_temp_env: None) -> None:  # ruff:ignore[unused-function-argument]  # isolates temp pipx home
    for python_version in ("3.11", "3.12", "3.13"):
        interpreter_python = (CTX.standalone_python_cachedir / python_version).joinpath(*_STANDALONE_EXECUTABLE)
        interpreter_python.parent.mkdir(parents=True)
        interpreter_python.touch()

        venv_dir = CTX.venvs / f"demo-{python_version}"
        venv_dir.mkdir(parents=True)
        metadata = PipxMetadata(venv_dir, read=False)
        metadata.main_package = replace(metadata.main_package, package=venv_dir.name, package_or_url=venv_dir.name)
        metadata.source_interpreter = interpreter_python
        metadata.write()


@pytest.mark.parametrize(
    ("make_download_error", "reported"),
    [
        pytest.param(partial(PipxError, "download blocked"), "download blocked", id="download-error"),
        pytest.param(partial(PermissionError, "download blocked"), "download blocked", id="filesystem-error"),
        pytest.param(
            # built inside the test, so the message wraps to the width the test sets
            partial(PipxError, "download blocked by a proxy that answers every request", backend_output="pip said no"),
            "download blocked by a proxy that answers every request\npip said no",
            id="unwrapped-with-installer-output",
        ),
    ],
)
@pytest.mark.usefixtures("three_standalone_envs")
def test_upgrade_standalone_interpreter_propagates_returned_errors_and_continues_other_interpreters(
    mocker: MockerFixture,
    capsys: pytest.CaptureFixture[str],
    monkeypatch: pytest.MonkeyPatch,
    make_download_error: Callable[[], PipxError | OSError],
    reported: str,
) -> None:
    monkeypatch.setenv("COLUMNS", "40")
    download_error: Final[PipxError | OSError] = make_download_error()

    def read_version(command: list[str], **_kwargs: int) -> subprocess.CompletedProcess[str]:
        python_version = Path(command[0]).relative_to(CTX.standalone_python_cachedir).parts[0]
        return subprocess.CompletedProcess(command, 0, stdout=f"Python {python_version}.0\n")

    def download_build(python_version: str, *, override: bool = False) -> str:
        del override
        if python_version == "3.11":
            raise download_error
        return str((CTX.standalone_python_cachedir / python_version).joinpath(*_STANDALONE_EXECUTABLE))

    def fake_reinstall(venv_dir: Path, *_args: object, **_kwargs: object) -> OperationResult[ReinstallData]:
        if venv_dir.name == "demo-3.12":
            error_msg = OutputMessage(text="reinstall refused", stream=OutputStream.STDERR, level=OutputLevel.ERROR)
            reinstall_error = OperationError(
                code="environment_reinstall_failed", message="reinstall refused", environment=venv_dir.name
            )
            return OperationResult(
                command=("reinstall",),
                data=ReinstallData(environments=()),
                messages=(error_msg,),
                exit_code=ExitCode(1),
                errors=(reinstall_error,),
            )
        return OperationResult(command=("reinstall",), data=ReinstallData(environments=()), succeeded=True)

    mocker.patch.object(standalone_python, "list_pythons", return_value=["3.11.1", "3.12.1", "3.13.1"], autospec=True)
    mocker.patch("pipx.commands.interpreter.subprocess.run", side_effect=read_version, autospec=True)
    mocker.patch.object(
        standalone_python, "download_python_build_standalone", side_effect=download_build, autospec=True
    )
    mocker.patch("pipx.commands.interpreter.reinstall", side_effect=fake_reinstall, autospec=True)

    exit_code: Final[int] = run_pipx_cli(["interpreter", "upgrade", "--output", "json"])

    document = json.loads(capsys.readouterr().out)
    errors = sorted(
        [(error["code"], error["environment"], error["message"]) for error in document["errors"]],
        key=operator.itemgetter(0),
    )
    assert (exit_code, document["status"], document["data"]["upgraded"], errors) == (
        1,
        "partial",
        [{"environment": "demo-3.13", "old_version": "3.13.0", "new_version": "3.13.1"}],
        [
            ("environment_reinstall_failed", "demo-3.12", "reinstall refused"),
            ("interpreter_upgrade_failed", None, f"Could not upgrade Python 3.11.1. {reported}"),
        ],
    )


@pytest.mark.usefixtures("pipx_temp_env", "mocked_github_api")
@pytest.mark.parametrize(
    "patch_pinned_standalone_envs",
    [pytest.param(("alpha", "beta", "gamma"), id="three-envs")],
    indirect=True,
)
def test_upgrade_standalone_interpreter_continues_after_lock_failure(
    patch_pinned_standalone_envs: tuple[str, str], capsys: pytest.CaptureFixture[str]
) -> None:
    old_version, new_version = patch_pinned_standalone_envs
    assert not run_pipx_cli(["unpin", "beta"])
    lock_path: Final[Path] = CTX.venvs / ".beta.lock"
    lock_path.unlink(missing_ok=True)
    lock_path.mkdir()
    capsys.readouterr()

    exit_code: Final[int] = run_pipx_cli(["interpreter", "upgrade", "--output", "json"])

    document = json.loads(capsys.readouterr().out)
    assert (
        exit_code,
        document["status"],
        sorted(document["data"]["upgraded"], key=operator.itemgetter("environment")),
        [(error["code"], error["environment"]) for error in document["errors"]],
    ) == (
        1,
        "partial",
        [
            {"environment": "alpha", "old_version": old_version, "new_version": new_version},
            {"environment": "gamma", "old_version": old_version, "new_version": new_version},
        ],
        [("interpreter_upgrade_failed", "beta")],
    )


@pytest.mark.usefixtures("pycowsay_on_fetched_python", "mocked_github_api")
def test_upgrade_standalone_interpreter_downloads_once_for_shared_minor(
    monkeypatch: pytest.MonkeyPatch,
    mocker: MockerFixture,
    standalone_python_index: Callable[[str], dict[str, float | list[tuple[str, str]]]],
) -> None:
    assert not run_pipx_cli([
        "install",
        "--fetch-python=always",
        "--python",
        "{}.{}.{}".format(*sys.version_info[:3]),
        PKG["black"]["spec"],
    ])
    newer_index: Final[dict[str, float | list[tuple[str, str]]]] = standalone_python_index(
        f"{sys.version_info[0]}.{sys.version_info[1]}.{sys.version_info[2] + 1}"
    )
    monkeypatch.setattr(standalone_python, "get_or_update_index", lambda **_: newer_index)
    download: Final[MockType] = mocker.spy(standalone_python, "download_python_build_standalone")

    assert not run_pipx_cli(["interpreter", "upgrade"])

    interpreter: Final[Path] = (CTX.standalone_python_cachedir / _TARGET_PYTHON_VERSION).joinpath(
        *_STANDALONE_EXECUTABLE
    )
    assert (
        download.call_count,
        PipxMetadata(CTX.venvs / "pycowsay").source_interpreter,
        PipxMetadata(CTX.venvs / "black").source_interpreter,
    ) == (1, interpreter, interpreter)


@pytest.mark.parametrize(
    ("recorded_version", "expected_upgrades"),
    [
        pytest.param(f"Python {_TARGET_PYTHON_VERSION}.{sys.version_info.micro}", 1, id="pending-rebuild"),
        pytest.param(f"Python {_TARGET_PYTHON_VERSION}.{sys.version_info.micro + 1}", 0, id="already-rebuilt"),
        pytest.param(3142, 0, id="malformed-version"),
    ],
)
@pytest.mark.usefixtures("pycowsay_on_fetched_python", "mocked_github_api")
def test_upgrade_standalone_interpreter_resumes_with_cached_build(
    monkeypatch: pytest.MonkeyPatch,
    mocker: MockerFixture,
    fake_process: FakeProcess,
    standalone_python_index: Callable[[str], dict[str, float | list[tuple[str, str]]]],
    capsys: pytest.CaptureFixture[str],
    *,
    recorded_version: str | int,
    expected_upgrades: int,
) -> None:
    new_version: Final[str] = f"{_TARGET_PYTHON_VERSION}.{sys.version_info.micro + 1}"
    old_version: Final[str] = f"{_TARGET_PYTHON_VERSION}.{sys.version_info.micro}"
    metadata_file: Final[Path] = CTX.venvs / "pycowsay" / PIPX_INFO_FILENAME
    payload = json.loads(metadata_file.read_text(encoding="utf-8"))
    payload["python_version"] = recorded_version
    metadata_file.write_text(json.dumps(payload), encoding="utf-8")
    (CTX.venvs / "unrelated").mkdir()
    (CTX.venvs / ".unrelated.lock").mkdir()
    newer_index: Final[dict[str, float | list[tuple[str, str]]]] = standalone_python_index(new_version)
    monkeypatch.setattr(standalone_python, "get_or_update_index", lambda **_: newer_index)
    executable: Final[Path] = (CTX.standalone_python_cachedir / _TARGET_PYTHON_VERSION).joinpath(
        *_STANDALONE_EXECUTABLE
    )
    fake_process.allow_unregistered(True)
    fake_process.register([str(executable), "--version"], stdout=f"Python {new_version}\n")
    download: Final[MockType] = mocker.spy(standalone_python, "download_python_build_standalone")

    assert not run_pipx_cli(["interpreter", "upgrade", "--output", "json"])

    document = json.loads(capsys.readouterr().out)
    assert (download.call_count, document["data"]["upgraded"]) == (
        0,
        [{"environment": "pycowsay", "old_version": old_version, "new_version": new_version}] * expected_upgrades,
    )


@pytest.mark.usefixtures("pycowsay_on_fetched_python", "mocked_github_api")
def test_upgrade_standalone_interpreter_reports_recorded_version_after_a_later_build(
    monkeypatch: pytest.MonkeyPatch,
    fake_process: FakeProcess,
    standalone_python_index: Callable[[str], dict[str, float | list[tuple[str, str]]]],
    capsys: pytest.CaptureFixture[str],
) -> None:
    recorded: Final[str] = f"{_TARGET_PYTHON_VERSION}.{sys.version_info.micro}"
    cached: Final[str] = f"{_TARGET_PYTHON_VERSION}.{sys.version_info.micro + 1}"
    latest: Final[str] = f"{_TARGET_PYTHON_VERSION}.{sys.version_info.micro + 2}"
    newer_index: Final[dict[str, float | list[tuple[str, str]]]] = standalone_python_index(latest)
    monkeypatch.setattr(standalone_python, "get_or_update_index", lambda **_: newer_index)
    executable: Final[Path] = (CTX.standalone_python_cachedir / _TARGET_PYTHON_VERSION).joinpath(
        *_STANDALONE_EXECUTABLE
    )
    fake_process.allow_unregistered(True)
    fake_process.register([str(executable), "--version"], stdout=f"Python {cached}\n")

    assert not run_pipx_cli(["interpreter", "upgrade", "--output", "json"])

    assert json.loads(capsys.readouterr().out)["data"]["upgraded"] == [
        {"environment": "pycowsay", "old_version": recorded, "new_version": latest}
    ]


@pytest.mark.usefixtures("pycowsay_on_fetched_python")
def test_interpreter_list_and_prune_match_unnormalized_standalone_interpreter_path(
    capsys: pytest.CaptureFixture[str],
) -> None:
    build_dir: Final[Path] = CTX.standalone_python_cachedir / _TARGET_PYTHON_VERSION
    _set_venv_source_interpreter(
        "pycowsay",
        (CTX.home / "other" / ".." / "py" / _TARGET_PYTHON_VERSION).joinpath(*_STANDALONE_EXECUTABLE),
    )

    assert not run_pipx_cli(["interpreter", "list"])
    listed: Final[str] = capsys.readouterr().out
    assert not run_pipx_cli(["interpreter", "prune"])
    capsys.readouterr()

    assert ("pycowsay" in listed, build_dir.is_dir()) == (True, True)


def _set_venv_source_interpreter(venv_name: str, source_interpreter: Path) -> None:
    metadata_file: Final[Path] = CTX.venvs / venv_name / PIPX_INFO_FILENAME
    payload = json.loads(metadata_file.read_text(encoding="utf-8"))
    payload["source_interpreter"] = str(source_interpreter)
    metadata_file.write_text(json.dumps(payload), encoding="utf-8")


@pytest.mark.usefixtures("pycowsay_on_fetched_python", "mocked_github_api")
def test_interpreter_upgrade_matches_unnormalized_standalone_interpreter_path(
    monkeypatch: pytest.MonkeyPatch,
    fake_process: FakeProcess,
    standalone_python_index: Callable[[str], dict[str, float | list[tuple[str, str]]]],
    capsys: pytest.CaptureFixture[str],
) -> None:
    old_version: Final[str] = f"{_TARGET_PYTHON_VERSION}.{sys.version_info.micro}"
    new_version: Final[str] = f"{_TARGET_PYTHON_VERSION}.{sys.version_info.micro + 1}"
    _set_venv_source_interpreter(
        "pycowsay",
        (CTX.home / "other" / ".." / "py" / _TARGET_PYTHON_VERSION).joinpath(*_STANDALONE_EXECUTABLE),
    )
    newer_index: Final[dict[str, float | list[tuple[str, str]]]] = standalone_python_index(new_version)
    monkeypatch.setattr(standalone_python, "get_or_update_index", lambda **_: newer_index)
    executable: Final[Path] = (CTX.standalone_python_cachedir / _TARGET_PYTHON_VERSION).joinpath(
        *_STANDALONE_EXECUTABLE
    )
    fake_process.allow_unregistered(True)
    fake_process.register([str(executable), "--version"], stdout=f"Python {new_version}\n")

    assert not run_pipx_cli(["interpreter", "upgrade", "--output", "json"])

    assert json.loads(capsys.readouterr().out)["data"]["upgraded"] == [
        {"environment": "pycowsay", "old_version": old_version, "new_version": new_version}
    ]


@pytest.mark.parametrize(
    "make_interpreter",
    [
        pytest.param(
            lambda: (CTX.home / "pyenv" / _TARGET_PYTHON_VERSION).joinpath(*_STANDALONE_EXECUTABLE),
            id="sibling-prefix",
        ),
        pytest.param(lambda: CTX.standalone_python_cachedir, id="cache-root"),
        pytest.param(
            lambda: (Path("py") / _TARGET_PYTHON_VERSION).joinpath(*_STANDALONE_EXECUTABLE),
            id="relative-path",
        ),
        pytest.param(
            lambda: CTX.standalone_python_cachedir / f"{_TARGET_PYTHON_VERSION}\x00" / "python",
            id="nul-byte-path",
        ),
    ],
)
@pytest.mark.usefixtures("mocked_github_api")
def test_interpreter_commands_ignore_non_standalone_or_invalid_paths(
    monkeypatch: pytest.MonkeyPatch,
    fake_process: FakeProcess,
    standalone_python_index: Callable[[str], dict[str, float | list[tuple[str, str]]]],
    capsys: pytest.CaptureFixture[str],
    make_interpreter: Callable[[], Path],
) -> None:
    new_version: Final[str] = f"{_TARGET_PYTHON_VERSION}.{sys.version_info.micro + 1}"
    executable: Final[Path] = _write_standalone_venv("pycowsay", make_interpreter())
    newer_index: Final[dict[str, float | list[tuple[str, str]]]] = standalone_python_index(new_version)
    monkeypatch.setattr(standalone_python, "get_or_update_index", lambda **_: newer_index)
    fake_process.allow_unregistered(True)
    fake_process.register([str(executable), "--version"], stdout=f"Python {new_version}\n")

    assert not run_pipx_cli(["interpreter", "list"])
    listed: Final[str] = capsys.readouterr().out
    assert not run_pipx_cli(["interpreter", "upgrade", "--output", "json"])
    upgraded: Final[list[dict[str, str]]] = json.loads(capsys.readouterr().out)["data"]["upgraded"]

    assert ("pycowsay" in listed, upgraded) == (False, [])


def _write_standalone_venv(venv_name: str, source_interpreter: Path) -> Path:
    executable: Final[Path] = (CTX.standalone_python_cachedir / _TARGET_PYTHON_VERSION).joinpath(
        *_STANDALONE_EXECUTABLE
    )
    executable.parent.mkdir(parents=True, exist_ok=True)
    executable.touch()
    venv: Final[Venv] = Venv(CTX.venvs / venv_name)
    venv.python_path.parent.mkdir(parents=True, exist_ok=True)
    venv.python_path.touch()
    metadata: Final[PipxMetadata] = PipxMetadata(venv.root, read=False)
    metadata.main_package = replace(
        metadata.main_package, package=venv_name, package_or_url=venv_name, package_version="0.0.0.2"
    )
    metadata.python_version = f"Python {_TARGET_PYTHON_VERSION}.{sys.version_info.micro}"
    metadata.source_interpreter = source_interpreter
    metadata.write()
    return executable


@SKIP_IF_WINDOWS
def test_interpreter_commands_match_standalone_under_symlinked_home(
    tmp_path: Path,
    mocker: MockerFixture,
    fake_process: FakeProcess,
    standalone_python_index: Callable[[str], dict[str, float | list[tuple[str, str]]]],
    capsys: pytest.CaptureFixture[str],
) -> None:
    (real_home := tmp_path / "real-home").mkdir()
    CTX.home.parent.mkdir(parents=True, exist_ok=True)
    CTX.home.symlink_to(real_home, target_is_directory=True)
    executable: Final[Path] = (CTX.standalone_python_cachedir / _TARGET_PYTHON_VERSION).joinpath(
        *_STANDALONE_EXECUTABLE
    )
    _write_standalone_venv("pycowsay", executable.resolve())

    new_version: Final[str] = f"{_TARGET_PYTHON_VERSION}.{sys.version_info.micro + 1}"
    newer_index: Final[dict[str, float | list[tuple[str, str]]]] = standalone_python_index(new_version)
    mocker.patch.object(standalone_python, "get_or_update_index", return_value=newer_index, autospec=True)
    mocker.patch(
        "pipx.commands.interpreter.reinstall",
        return_value=OperationResult(command=("reinstall",), data=ReinstallData(environments=()), succeeded=True),
        autospec=True,
    )
    fake_process.allow_unregistered(True)
    fake_process.register([str(executable), "--version"], stdout=f"Python {new_version}\n")

    assert not run_pipx_cli(["interpreter", "list"])
    listed: Final[str] = capsys.readouterr().out
    assert not run_pipx_cli(["interpreter", "upgrade", "--output", "json"])
    upgraded: Final[list[dict[str, str]]] = json.loads(capsys.readouterr().out)["data"]["upgraded"]
    assert not run_pipx_cli(["interpreter", "prune"])
    capsys.readouterr()

    assert ("pycowsay" in listed, upgraded, (CTX.standalone_python_cachedir / _TARGET_PYTHON_VERSION).is_dir()) == (
        True,
        [
            {
                "environment": "pycowsay",
                "old_version": f"{_TARGET_PYTHON_VERSION}.{sys.version_info.micro}",
                "new_version": new_version,
            }
        ],
        True,
    )


def test_interpreter_prune_keeps_build_recorded_as_its_directory(capsys: pytest.CaptureFixture[str]) -> None:
    build_dir: Final[Path] = CTX.standalone_python_cachedir / _TARGET_PYTHON_VERSION
    _write_standalone_venv("pycowsay", build_dir)

    assert not run_pipx_cli(["interpreter", "list"])
    listed: Final[str] = capsys.readouterr().out
    assert not run_pipx_cli(["interpreter", "prune"])
    capsys.readouterr()

    assert ("pycowsay" in listed, build_dir.is_dir()) == (True, True)


@SKIP_IF_WINDOWS
def test_interpreter_prune_keeps_build_linked_out_of_cache(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    build_dir: Final[Path] = CTX.standalone_python_cachedir / _TARGET_PYTHON_VERSION
    (outside := tmp_path / "outside").mkdir()
    build_dir.parent.mkdir(parents=True)
    build_dir.symlink_to(outside, target_is_directory=True)
    _write_standalone_venv("pycowsay", build_dir.joinpath(*_STANDALONE_EXECUTABLE))

    assert not run_pipx_cli(["interpreter", "list"])
    listed: Final[str] = capsys.readouterr().out
    assert not run_pipx_cli(["interpreter", "prune"])
    capsys.readouterr()

    assert ("pycowsay" in listed, build_dir.is_dir()) == (True, True)


@pytest.mark.parametrize("error_type", [OSError, RuntimeError])
def test_interpreter_prune_keeps_build_of_unresolvable_interpreter(
    mocker: MockerFixture, capsys: pytest.CaptureFixture[str], *, error_type: type[Exception]
) -> None:
    build_dir: Final[Path] = CTX.standalone_python_cachedir / _TARGET_PYTHON_VERSION
    failing_path: Final[Path] = build_dir.joinpath(*_STANDALONE_EXECUTABLE)
    _write_standalone_venv("pycowsay", failing_path)
    original_resolve = Path.resolve

    def fail_for_target(path: Path, strict: bool = False) -> Path:
        if path == failing_path:
            raise error_type
        return original_resolve(path, strict=strict)

    mocker.patch.object(Path, "resolve", autospec=True, side_effect=fail_for_target)

    assert not run_pipx_cli(["interpreter", "list"])
    listed: Final[str] = capsys.readouterr().out
    assert not run_pipx_cli(["interpreter", "prune"])
    capsys.readouterr()

    assert ("pycowsay" in listed, build_dir.is_dir()) == (True, True)


@pytest.mark.parametrize(
    "version",
    [
        pytest.param("3.python99", id="embedded-python"),
        pytest.param("pythonpython3.99", id="repeated-python"),
        pytest.param("3.99python", id="trailing-python"),
        pytest.param("3.cpython99", id="embedded-cpython"),
    ],
)
@pytest.mark.usefixtures("pipx_temp_env")
def test_download_standalone_python_rejects_non_leading_python_prefix(
    published_darwin_release: tuple[Path, Callable[[bytes], MockType]],
    version: str,
) -> None:
    published_darwin_release[1](_python_archive_bytes())

    with pytest.raises(PipxError, match="expected a version"):
        standalone_python.download_python_build_standalone(version)


@pytest.mark.parametrize("version", ["python3.99", "cpython3.99"])
@pytest.mark.usefixtures("pipx_temp_env")
def test_download_standalone_python_accepts_leading_python_prefix(
    published_darwin_release: tuple[Path, Callable[[bytes], MockType]],
    version: str,
) -> None:
    published_darwin_release[1](_python_archive_bytes())

    assert Path(standalone_python.download_python_build_standalone(version)).is_file()


@pytest.mark.usefixtures("pipx_temp_env")
def test_early_python_311_allows_dot_directory(
    monkeypatch: pytest.MonkeyPatch,
    published_darwin_release: tuple[Path, Callable[[bytes], MockType]],
) -> None:
    monkeypatch.delattr(tarfile, "data_filter", raising=False)
    archive: Final[io.BytesIO] = io.BytesIO()
    with tarfile.open(fileobj=archive, mode="w:gz") as python_tar:
        _add_links(python_tar, [(".", tarfile.DIRTYPE, "")])
        python_tar.addfile(tarfile.TarInfo("/".join(("python", *_STANDALONE_EXECUTABLE))), io.BytesIO())
    published_darwin_release[1](archive.getvalue())

    assert Path(standalone_python.download_python_build_standalone("3.99")).is_file()


@pytest.mark.usefixtures("pipx_temp_env")
def test_early_python_311_rejects_absolute_member_inside_download_dir(
    monkeypatch: pytest.MonkeyPatch,
    published_darwin_release: tuple[Path, Callable[[bytes], MockType]],
) -> None:
    monkeypatch.delattr(tarfile, "data_filter", raising=False)
    cache_dir, publish = published_darwin_release
    download_dir: Final[Path] = cache_dir.resolve() / ".3.99.incoming" / "download"
    archive: Final[io.BytesIO] = io.BytesIO()
    with tarfile.open(fileobj=archive, mode="w:gz") as python_tar:
        python_tar.addfile(tarfile.TarInfo(f"{download_dir.as_posix()}/python/bin/python3"), io.BytesIO())
    publish(archive.getvalue())

    with pytest.raises(PipxError, match="outside"):
        standalone_python.download_python_build_standalone("3.99")


@SKIP_IF_WINDOWS
@pytest.mark.usefixtures("pipx_temp_env")
def test_early_python_311_rejects_posix_absolute_symlink_when_normpath_uses_backslashes(
    monkeypatch: pytest.MonkeyPatch,
    published_darwin_release: tuple[Path, Callable[[bytes], MockType]],
) -> None:
    monkeypatch.delattr(tarfile, "data_filter", raising=False)
    real_normpath = os.path.normpath
    monkeypatch.setattr(
        os.path,
        "normpath",
        lambda path: ntpath.normpath(path) if path == "/etc/passwd" else real_normpath(path),
    )
    archive: Final[io.BytesIO] = io.BytesIO()
    with tarfile.open(fileobj=archive, mode="w:gz") as python_tar:
        python_tar.addfile(tarfile.TarInfo("python/bin/python3"), io.BytesIO())
        _add_links(python_tar, [("python/escape", tarfile.SYMTYPE, "/etc/passwd")])
    published_darwin_release[1](archive.getvalue())

    with pytest.raises(PipxError, match="outside"):
        standalone_python.download_python_build_standalone("3.99")
