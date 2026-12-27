from __future__ import annotations

import json
import os
import sys
import traceback
from concurrent.futures import ThreadPoolExecutor
from email.message import Message
from http.client import HTTPResponse
from io import BytesIO
from pathlib import Path
from tempfile import TemporaryDirectory
from threading import Barrier
from typing import TYPE_CHECKING, Final
from urllib.error import HTTPError, URLError
from urllib.request import FileHandler, FTPHandler, HTTPHandler, HTTPSHandler, Request
from urllib.response import addinfourl
from zipfile import ZipFile

import pytest

from harness import SKIP_IF_WINDOWS, run_pipx_cli
from pipx.paths import CTX
from pipx.pipx_metadata_file import PipxMetadata
from pipx.redact import redact_url_credentials
from pipx.script import (
    ScriptMetadata,
    download_script,
    installable_script,
    is_script_spec,
    local_script,
    read_script_metadata,
    script_installer_args,
    script_name_from_spec,
    validate_script_install,
)
from pipx.subprocess_runner import run_subprocess
from pipx.util import PipxError, owner_only_file_lock

if TYPE_CHECKING:
    from collections.abc import Callable

    from filelock import BaseFileLock
    from pytest_mock import MockerFixture, MockType


@pytest.mark.parametrize(
    "package_spec",
    [
        pytest.param("https://[::1/script.py", id="unclosed-ipv6-bracket"),
        pytest.param("https://[invalid]/package.whl", id="invalid-ipv6-host"),
        pytest.param("https://example\uff0f.com/script.py", id="nfkc-breaks-host"),
    ],
)
def test_malformed_url_is_not_a_script(package_spec: str) -> None:
    assert local_script(package_spec) is None
    assert is_script_spec(package_spec) is False
    assert script_name_from_spec(package_spec, ()) is None


@pytest.mark.parametrize("status", [pytest.param(status, id=str(status)) for status in (301, 302, 303, 307, 308)])
def test_download_script_rejects_https_to_http_redirect_before_connecting(mocker: MockerFixture, status: int) -> None:
    stream: Final[BytesIO] = BytesIO(b"")
    http_open: Final[MockType] = mocker.patch.object(HTTPHandler, "http_open", autospec=True)
    mocker.patch.object(
        HTTPSHandler,
        "https_open",
        autospec=True,
        side_effect=lambda _self, req: _url_response(
            req.full_url, status, {"Location": "http://mirror.example.invalid/tool.py"}, stream=stream
        ),
    )

    with pytest.raises(PipxError, match=r"Refusing to follow redirect from https://example\.invalid/tool\.py"):
        download_script("https://example.invalid/tool.py")

    assert (http_open.call_count, stream.closed) == (0, True)


def _url_response(
    url: str, status: int, headers: dict[str, str], body: bytes = b"", stream: BytesIO | None = None
) -> _TestResponse:
    message: Final[Message] = Message()
    for name, value in headers.items():
        message[name] = value
    response: Final[_TestResponse] = _TestResponse(stream or BytesIO(body), message, url, status)
    response.msg = "Found" if status in {301, 302, 303, 307, 308} else "OK"
    return response


class _TestResponse(addinfourl):
    msg: str


def test_download_script_rejects_redirect_downgrade_after_https_upgrade(mocker: MockerFixture) -> None:
    http_open: Final[MockType] = mocker.patch.object(
        HTTPHandler,
        "http_open",
        autospec=True,
        side_effect=[
            _url_response("http://example.invalid/tool.py", 302, {"Location": "https://example.invalid/tool.py"})
        ],
    )
    mocker.patch.object(
        HTTPSHandler,
        "https_open",
        autospec=True,
        side_effect=lambda _self, req: _url_response(
            req.full_url, 302, {"Location": "http://mirror.example.invalid/tool.py"}
        ),
    )

    with pytest.raises(PipxError, match=r"Refusing to follow redirect from https://example\.invalid/tool\.py"):
        download_script("http://example.invalid/tool.py")

    assert http_open.call_count == 1


@pytest.mark.parametrize(
    ("source_url", "location"),
    [
        pytest.param("https://example.invalid/tool.py", "ftp://example.invalid/tool.py", id="https-to-ftp"),
        pytest.param("https://example.invalid/tool.py", "file:///tmp/tool.py", id="https-to-file"),
        pytest.param("http://example.invalid/tool.py", "ftp://example.invalid/tool.py", id="http-to-ftp"),
        pytest.param("http://example.invalid/tool.py", "file:///tmp/tool.py", id="http-to-file"),
    ],
)
def test_download_script_rejects_disallowed_redirect_scheme(
    mocker: MockerFixture, source_url: str, location: str
) -> None:
    ftp_open: Final[MockType] = mocker.patch.object(FTPHandler, "ftp_open", autospec=True)
    file_open: Final[MockType] = mocker.patch.object(FileHandler, "file_open", autospec=True)
    mocker.patch.object(
        HTTPSHandler,
        "https_open",
        autospec=True,
        side_effect=lambda _self, req: _url_response(req.full_url, 302, {"Location": location}),
    )
    mocker.patch.object(
        HTTPHandler,
        "http_open",
        autospec=True,
        side_effect=lambda _self, req: _url_response(req.full_url, 302, {"Location": location}),
    )

    with pytest.raises(PipxError):
        download_script(source_url)

    assert (ftp_open.call_count, file_open.call_count) == (0, 0)


@pytest.mark.parametrize(
    ("source_url", "location", "expected_final_url"),
    [
        pytest.param(
            "https://example.invalid/dir/start.py",
            "https://cdn.example.invalid/final.py",
            "https://cdn.example.invalid/final.py",
            id="https-absolute",
        ),
        pytest.param(
            "https://example.invalid/dir/start.py",
            "/other/final.py",
            "https://example.invalid/other/final.py",
            id="https-root-relative",
        ),
        pytest.param(
            "https://example.invalid/dir/start.py",
            "final.py",
            "https://example.invalid/dir/final.py",
            id="https-path-relative",
        ),
        pytest.param(
            "https://example.invalid/dir/start.py",
            "//cdn.example.invalid/final.py",
            "https://cdn.example.invalid/final.py",
            id="https-scheme-relative",
        ),
        pytest.param(
            "http://example.invalid/start.py",
            "https://example.invalid/final.py",
            "https://example.invalid/final.py",
            id="http-to-https-upgrade",
        ),
        pytest.param(
            "http://example.invalid/dir/start.py",
            "/final.py",
            "http://example.invalid/final.py",
            id="http-relative",
        ),
    ],
)
def test_download_script_follows_allowed_redirects(
    mocker: MockerFixture, source_url: str, location: str, expected_final_url: str
) -> None:
    visited: Final[list[str]] = []

    def respond(_handler: HTTPHandler | HTTPSHandler, req: Request) -> addinfourl:
        visited.append(req.full_url)
        if len(visited) == 1:
            return _url_response(req.full_url, 302, {"Location": location})
        return _url_response(req.full_url, 200, {"Content-Type": "text/plain; charset=utf-8"}, b"print('ok')\n")

    mocker.patch.object(HTTPSHandler, "https_open", autospec=True, side_effect=respond)
    mocker.patch.object(HTTPHandler, "http_open", autospec=True, side_effect=respond)

    assert download_script(source_url) == "print('ok')\n"
    assert visited == [source_url, expected_final_url]


@pytest.mark.parametrize(
    "location",
    [
        pytest.param("http://alice:s3cr3t@example.invalid/tool.py", id="downgrade-with-credentials"),
        pytest.param("https://alice:s3cr3t@example.invalid/tool.py", id="https-with-credentials"),
    ],
)
def test_download_script_redirect_masks_credentials(mocker: MockerFixture, location: str) -> None:
    mocker.patch.object(
        HTTPSHandler,
        "https_open",
        autospec=True,
        side_effect=lambda _self, req: _url_response(req.full_url, 302, {"Location": location}),
    )

    with pytest.raises(PipxError) as error:
        download_script("https://example.invalid/tool.py")

    report: Final[str] = "".join(traceback.format_exception(error.value))
    assert ("****:****@" in report, "s3cr3t" in report) == (True, False)


@pytest.mark.parametrize("command", [pytest.param("install", id="install"), pytest.param("run", id="run")])
@pytest.mark.usefixtures("pipx_temp_env")
def test_script_url_https_to_http_redirect_is_rejected(
    mocker: MockerFixture, capsys: pytest.CaptureFixture[str], command: str
) -> None:
    target: Final[str] = "http://mirror.example.invalid/tool.py"
    http_open: Final[MockType] = mocker.patch.object(HTTPHandler, "http_open", autospec=True)
    mocker.patch.object(
        HTTPSHandler,
        "https_open",
        autospec=True,
        side_effect=lambda _self, req: _url_response(req.full_url, 302, {"Location": target}),
    )

    assert run_pipx_cli([command, "https://example.invalid/tool.py"]) == 1

    error: Final[str] = " ".join(capsys.readouterr().err.split())
    assert (
        error.endswith(f"Refusing to follow redirect from https://example.invalid/tool.py to {target}."),
        http_open.call_count,
    ) == (True, 0)


def test_download_script_rejects_malformed_redirect_location(mocker: MockerFixture) -> None:
    mocker.patch.object(
        HTTPSHandler,
        "https_open",
        autospec=True,
        side_effect=lambda _self, req: _url_response(req.full_url, 302, {"Location": "https://[::1/tool.py"}),
    )

    with pytest.raises(PipxError, match=r"^Unable to read script https://example\.invalid/tool\.py: "):
        download_script("https://example.invalid/tool.py")


def test_download_script_masks_credentials_in_http_error(urlopen: MockType) -> None:
    stream: Final[BytesIO] = BytesIO()
    urlopen.side_effect = HTTPError(
        "https://example.invalid/tool.py",
        403,
        "Unable to access https://placeholder:example@mirror.example.invalid/tool.py",
        Message(),
        stream,
    )

    with pytest.raises(PipxError) as error:
        download_script("https://example.invalid/tool.py")

    report: Final[str] = "".join(traceback.format_exception(error.value))
    assert ("****:****@" in report, "placeholder:example" in report, stream.closed) == (True, False, True)


def test_read_script_metadata() -> None:
    metadata: Final[ScriptMetadata | None] = read_script_metadata(
        """# /// script
# dependencies = ["requests >= 2"]
# requires-python = ">=3.10"
# ///
"""
    )

    assert metadata == ScriptMetadata(dependencies=("requests>=2",), requires_python=">=3.10")


def test_read_script_metadata_path(tmp_path: Path) -> None:
    script: Final[Path] = tmp_path / "app.py"
    script.write_text("# /// script\n# dependencies = []\n# ///\n", encoding="utf-8-sig", newline="\r\n")

    assert read_script_metadata(script) == ScriptMetadata(
        dependencies=(), requires_python=None, follows_byte_order_mark=True
    )


@pytest.mark.parametrize(
    ("quote", "line"),
    [
        pytest.param('"""', "# ///", id="basic-string-closing"),
        pytest.param("'''", "# ///", id="literal-string-closing"),
        pytest.param('"""', "# /// other", id="basic-string-header"),
    ],
)
def test_read_script_metadata_delimiter_in_multiline_string(quote: str, line: str) -> None:
    content: Final[str] = (
        f'# /// script\n# dependencies = ["demo"]\n# [tool.demo]\n# text = {quote}\n{line}\n# {quote}\n# ///\n'
    )

    assert read_script_metadata(content) == ScriptMetadata(dependencies=("demo",), requires_python=None)


def test_read_script_metadata_missing() -> None:
    assert read_script_metadata("print('hello')\n") is None


@pytest.mark.parametrize(
    ("content", "message", "error_type"),
    [
        pytest.param(
            "# /// script\n# dependencies = [1]\n# ///\n",
            "dependencies.*array of strings",
            PipxError,
            id="dependencies",
        ),
        pytest.param(
            '# /// script\n# dependencies = ["???"]\n# ///\n',
            "Invalid requirement",
            PipxError,
            id="requirement",
        ),
        pytest.param(
            "# /// script\n# dependencies = []\n# requires-python = []\n# ///\n",
            "requires-python.*string",
            PipxError,
            id="requires-python-type",
        ),
        pytest.param(
            '# /// script\n# dependencies = []\n# requires-python = "invalid"\n# ///\n',
            "Invalid.*requires-python",
            PipxError,
            id="requires-python-value",
        ),
        pytest.param(
            "# /// pyproject\n# dependencies = []\n# ///\n",
            "obsolete.*pyproject",
            ValueError,
            id="obsolete",
        ),
        pytest.param(
            "# /// script\n# dependencies = []\n# ///\n\n# /// script\n# dependencies = []\n# ///\n",
            "Multiple",
            ValueError,
            id="multiple",
        ),
        pytest.param(
            "# /// script\n# dependencies = []\n# ///\n# /// script\n# dependencies = []\n# ///\n",
            "Invalid statement",
            ValueError,
            id="adjacent",
        ),
    ],
)
def test_read_script_metadata_invalid(content: str, message: str, error_type: type[Exception]) -> None:
    with pytest.raises(error_type, match=message):
        read_script_metadata(content)


@pytest.mark.parametrize(
    ("spec", "expected_apps", "name"),
    [
        pytest.param("https://example.invalid/My_App.py", (), "my-app", id="url"),
        pytest.param("https://example.invalid/app.py?version=1", ("Other_App",), "other-app", id="override"),
        pytest.param("https://example.invalid/app.whl", (), None, id="package"),
    ],
)
def test_script_name_from_spec(spec: str, expected_apps: tuple[str, ...], name: str | None) -> None:
    assert script_name_from_spec(spec, expected_apps) == name


@pytest.mark.parametrize(
    ("spec", "name"),
    [
        pytest.param("https://example.invalid/My_App.py?download=1", "my-app", id="script-url"),
        pytest.param("app @ https://example.invalid/app.py", None, id="named-https"),
        pytest.param("app[extra] @ file:///example/app.py", None, id="named-file"),
    ],
)
def test_nonlocal_script_specs_skip_filesystem(spec: str, name: str | None, mocker: MockerFixture) -> None:
    is_file: Final[MockType] = mocker.patch.object(Path, "is_file", autospec=True, return_value=False)

    assert (script_name_from_spec(spec, ()), is_file.call_count) == (name, 0)


@pytest.mark.parametrize("filename", [pytest.param("My_App.py", id="suffix"), pytest.param("My_App", id="no-suffix")])
@pytest.mark.parametrize(
    "directory",
    [
        pytest.param("scripts", id="plain"),
        pytest.param("scripts#123", id="hash"),
        pytest.param("Project #123", id="space-and-hash"),
        pytest.param("scripts@home", id="at-sign"),
    ],
)
def test_script_name_from_spec_path(tmp_path: Path, directory: str, filename: str) -> None:
    (script_dir := tmp_path / directory).mkdir()
    (script := script_dir / filename).write_text("# /// script\n# dependencies = []\n# ///\n", encoding="utf-8")

    assert script_name_from_spec(str(script), ()) == "my-app"


def test_script_name_from_spec_binary_without_suffix(tmp_path: Path) -> None:
    binary: Final[Path] = tmp_path / "binary"
    binary.write_bytes(b"\xff\xfe")

    assert script_name_from_spec(str(binary), ()) is None


@pytest.mark.parametrize(
    ("spec", "name"),
    [
        pytest.param("my_app", None, id="bare-name"),
        pytest.param("./my_app", "my-app", id="relative-path"),
    ],
)
def test_script_name_from_spec_without_suffix_needs_a_path(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, spec: str, name: str | None
) -> None:
    monkeypatch.chdir(tmp_path)
    (tmp_path / "my_app").write_text("# /// script\n# dependencies = []\n# ///\n", encoding="utf-8")

    assert script_name_from_spec(spec, ()) == name


@SKIP_IF_WINDOWS
@pytest.mark.parametrize(
    "url",
    [
        pytest.param("https://example.invalid/app.py", id="py-suffix"),
        pytest.param("https://example.invalid/app", id="no-suffix"),
        pytest.param("file:///srv/app.py", id="file-url"),
    ],
)
def test_local_script_ignores_file_below_cwd_named_like_url(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, url: str
) -> None:
    monkeypatch.chdir(tmp_path)
    (lookalike := tmp_path / url).parent.mkdir(parents=True)
    lookalike.write_text("# /// script\n# dependencies = []\n# ///\n", encoding="utf-8")

    assert local_script(url) is None


@SKIP_IF_WINDOWS
def test_installable_script_downloads_url_over_file_below_cwd(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, urlopen: MockType
) -> None:
    monkeypatch.chdir(tmp_path)
    url: Final[str] = "https://example.invalid/app.py"
    (lookalike := tmp_path / url).parent.mkdir(parents=True)
    lookalike.write_text("# /// script\n# dependencies = []\n# ///\nprint('local')\n", encoding="utf-8")
    remote: Final[str] = "# /// script\n# dependencies = []\n# ///\nprint('remote')\n"
    urlopen.return_value.configure_mock(**{
        "read.return_value": remote.encode(),
        "headers.get_content_charset.return_value": "utf-8",
        "length": 0,
    })

    with installable_script("app", url, ()) as wheel, ZipFile(wheel) as archive:
        assert archive.read("_pipx_script_app/_script.py").decode() == remote


@SKIP_IF_WINDOWS
def test_private_script_stages_installer_files_inside_the_environment(
    inline_script: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    inline_script.chmod(0o600)
    root: Final[Path] = inline_script.parent / "venv"
    root.mkdir()
    shared_bytecode: Final[Path] = inline_script.parent / "bytecode"
    monkeypatch.setenv("PYTHONPYCACHEPREFIX", str(shared_bytecode))
    command: Final[list[str]] = [
        sys.executable,
        "-c",
        "import json, sys, tempfile; print(json.dumps([tempfile.gettempdir(), sys.pycache_prefix]))",
    ]
    with script_installer_args(str(inline_script), root, [], uv=True):
        assert json.loads(run_subprocess(command).stdout) == [str(root), None]
    assert json.loads(run_subprocess(command).stdout)[1] == str(shared_bytecode)


@SKIP_IF_WINDOWS
def test_public_script_can_be_installed_globally() -> None:
    with TemporaryDirectory(dir="/tmp") as directory:
        root: Final[Path] = Path(directory)
        root.chmod(0o755)
        source: Final[Path] = root / "hello.py"
        source.touch(mode=0o644)
        source.chmod(0o644)
        CTX.make_global()
        assert validate_script_install(str(source), []) is False


@SKIP_IF_WINDOWS
def test_private_script_requires_an_accessible_environment(inline_script: Path) -> None:
    inline_script.chmod(0o600)
    with (
        pytest.raises(PipxError, match="Could not protect the private script environment missing"),
        script_installer_args(str(inline_script), inline_script.parent / "missing", [], uv=False),
    ):
        pass


@SKIP_IF_WINDOWS
def test_script_checks_access_to_parent_directories(inline_script: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    inline_script.chmod(0o644)
    original_stat = Path.stat

    def unavailable(path: Path, *, follow_symlinks: bool = True) -> os.stat_result:
        if path == inline_script.parent:
            raise PermissionError(path)
        return original_stat(path, follow_symlinks=follow_symlinks)

    monkeypatch.setattr(Path, "stat", unavailable)
    with pytest.raises(PipxError, match="Could not check permissions"):
        validate_script_install(str(inline_script), [])


def test_script_wheel_version_uses_the_installation_key(inline_script: Path) -> None:
    with installable_script("hello", str(inline_script), ()) as first:
        original: Final[str] = Path(first).name
    with installable_script("hello", str(inline_script), ()) as second:
        assert Path(second).name == original
    (CTX.home / ".script-key").unlink()
    with installable_script("hello", str(inline_script), ()) as third:
        assert Path(third).name != original


@pytest.fixture(params=[pytest.param(False, id="create"), pytest.param(True, id="repair")])
def script_key_store(request: pytest.FixtureRequest) -> None:
    CTX.home.mkdir(parents=True, exist_ok=True)
    if request.param:
        (CTX.home / ".script-key").write_bytes(b"incomplete")


@pytest.mark.usefixtures("script_key_store")
def test_concurrent_script_installs_share_one_version(inline_script: Path, mocker: MockerFixture) -> None:
    waiting: Final[Barrier] = Barrier(2, timeout=10)

    def acquire_together(path: Path) -> BaseFileLock:
        waiting.wait()
        return owner_only_file_lock(path)

    def wheel_name() -> str:
        with installable_script("hello", str(inline_script), ()) as wheel:
            return Path(wheel).name

    mocker.patch("pipx.cache_key.owner_only_file_lock", autospec=True, side_effect=acquire_together)
    with ThreadPoolExecutor(max_workers=2) as workers:
        installs = [workers.submit(wheel_name) for _ in range(2)]
    assert [install.result() for install in installs] == [wheel_name()] * 2


@SKIP_IF_WINDOWS
def test_script_wheel_creates_its_own_key_at_a_link(inline_script: Path) -> None:
    CTX.home.mkdir(parents=True, exist_ok=True)
    original: Final[Path] = CTX.home / "other-key"
    original.write_bytes(b"x" * 32)
    original.chmod(0o600)
    key: Final[Path] = CTX.home / ".script-key"
    key.symlink_to(original)
    with installable_script("hello", str(inline_script), ()):
        assert (key.is_symlink(), key.read_bytes() != original.read_bytes()) == (False, True)


def test_script_wheel_rejects_an_unreadable_key_path(inline_script: Path) -> None:
    CTX.home.parent.mkdir(parents=True, exist_ok=True)
    CTX.home.touch()
    with (
        pytest.raises(PipxError, match="Could not read or create the script version key"),
        installable_script("hello", str(inline_script), ()),
    ):
        pass


def test_script_wheel_requires_a_usable_key(inline_script: Path) -> None:
    CTX.home.mkdir(parents=True, exist_ok=True)
    (CTX.home / ".script-key").mkdir()
    with (
        pytest.raises(PipxError, match="Could not read or create the script version key"),
        installable_script("hello", str(inline_script), ()),
    ):
        pass


@pytest.mark.parametrize("charset", [pytest.param("utf-8", id="declared"), pytest.param(None, id="undeclared")])
def test_download_script_drops_byte_order_mark(urlopen: MockType, charset: str | None) -> None:
    urlopen.return_value.configure_mock(**{
        "read.return_value": "print('ok')\n".encode("utf-8-sig"),
        "headers.get_content_charset.return_value": charset,
        "length": 0,
    })

    assert download_script("https://example.invalid/app.py") == "print('ok')\n"


@pytest.fixture
def urlopen(mocker: MockerFixture) -> MockType:
    response: Final[MockType] = mocker.create_autospec(HTTPResponse, instance=True)
    response.__enter__.return_value = response
    response.headers = mocker.create_autospec(Message, instance=True)
    response.chunked = False
    response.length = 0
    return mocker.patch("pipx.script._urlopen", return_value=response, autospec=True)


def test_installable_script_rejects_name_mismatch() -> None:
    with (
        pytest.raises(PipxError, match="does not match"),
        installable_script("other", "https://example.invalid/app.py", ()),
    ):
        pass


@pytest.mark.parametrize(
    ("spec", "expected_apps", "message"),
    [
        pytest.param("https://example.invalid/app.py", ("first", "second"), "one --app", id="multiple"),
        pytest.param("https://example.invalid/app.py", ("bad/app",), "'bad/app'", id="slash"),
        pytest.param("https://example.invalid/_helper.py", (), "'_helper'", id="leading-underscore"),
        pytest.param("https://example.invalid/helper_.py", (), "'helper_'", id="trailing-underscore"),
        pytest.param("https://example.invalid/app.py", ("helper-",), "'helper-'", id="trailing-hyphen"),
        pytest.param("https://example.invalid/app.py", ("helper.",), r"'helper\.'", id="trailing-dot"),
        pytest.param("https://example.invalid/app.py", ("_",), "'_'", id="only-separator"),
    ],
)
def test_script_name_from_spec_invalid(spec: str, expected_apps: tuple[str, ...], message: str) -> None:
    with pytest.raises(PipxError, match=message):
        script_name_from_spec(spec, expected_apps)


def test_download_script_bounds_the_response_size(urlopen: MockType) -> None:
    urlopen.return_value.configure_mock(**{
        "read.return_value": b"x" * (10 * 1024 * 1024 + 1),
        "headers.get_content_charset.return_value": "utf-8",
    })

    with pytest.raises(PipxError, match="larger than"):
        download_script("https://example.invalid/big.py")


def test_download_script_bounds_the_wait(urlopen: MockType) -> None:
    urlopen.return_value.configure_mock(
        length=None,
        chunked=True,
        **{"read.return_value": b"print('hi')\n", "headers.get_content_charset.return_value": "utf-8"},
    )

    download_script("https://example.invalid/app.py")

    assert urlopen.call_args.kwargs["timeout"] == 30


def test_download_script_requires_http_body_framing(urlopen: MockType) -> None:
    urlopen.return_value.length = None

    with pytest.raises(PipxError) as error:
        download_script("https://example.invalid/app.py")

    assert "must be served with a Content-Length or chunked transfer encoding" in error.value.raw_message
    urlopen.return_value.read.assert_not_called()


def test_read_script_metadata_invalid_requirement_hides_url_credentials() -> None:
    dependency: Final[str] = "pycowsay http://u:s3cr3ttok@host/pycowsay.whl"

    with pytest.raises(PipxError) as error:
        read_script_metadata(f'# /// script\n# dependencies = ["{dependency}"]\n# ///\n')

    report: Final[str] = "".join(traceback.format_exception(error.value))
    assert (f"Invalid requirement {redact_url_credentials(dependency)}:" in report, "s3cr3ttok" in report) == (
        True,
        False,
    )


@pytest.mark.parametrize(
    ("body", "charset", "cause"),
    [
        pytest.param(b"\xff", "utf-8", UnicodeDecodeError, id="undecodable"),
        pytest.param(b"x", "no-such-charset", LookupError, id="unknown-charset"),
    ],
)
def test_download_script_reports_decode_failure(
    urlopen: MockType, body: bytes, charset: str, cause: type[Exception]
) -> None:
    urlopen.return_value.configure_mock(**{
        "read.return_value": body,
        "headers.get_content_charset.return_value": charset,
    })

    with pytest.raises(PipxError, match=r"^Unable to read script https://example\.invalid/app\.py: ") as error:
        download_script("https://example.invalid/app.py")
    assert isinstance(error.value.__cause__, cause)


@pytest.mark.parametrize(
    ("userinfo", "masked"),
    [pytest.param("alice:s3cr3t@", "****:****@", id="password"), pytest.param("t0ken@", "****@", id="token")],
)
@pytest.mark.parametrize("command", [pytest.param("install", id="install"), pytest.param("run", id="run")])
@pytest.mark.usefixtures("pipx_temp_env")
def test_script_url_with_credentials_is_rejected_masked(
    capsys: pytest.CaptureFixture[str], command: str, userinfo: str, masked: str
) -> None:
    assert run_pipx_cli([command, f"https://{userinfo}localhost/tool.py"]) == 1

    assert f"Script URL https://{masked}localhost/tool.py must not contain credentials." in capsys.readouterr().err


@pytest.mark.parametrize("command", [pytest.param("install", id="install"), pytest.param("run", id="run")])
@pytest.mark.usefixtures("pipx_temp_env")
def test_script_url_with_invalid_port_reports_url(capsys: pytest.CaptureFixture[str], command: str) -> None:
    assert run_pipx_cli([command, "https://localhost:port/tool.py"]) == 1

    assert "Unable to read script https://localhost:port/tool.py: nonnumeric port: 'port'" in capsys.readouterr().err


@pytest.mark.usefixtures("pipx_temp_env")
def test_run_ftp_script_url_passes_credentials_to_urllib(mocker: MockerFixture) -> None:
    urlopen: Final[MockType] = mocker.patch("pipx.script._urlopen", side_effect=URLError("refused"), autospec=True)

    assert run_pipx_cli(["run", "ftp://alice:s3cr3t@localhost/tool.py"]) == 1

    assert urlopen.call_args.args[0] == "ftp://alice:s3cr3t@localhost/tool.py"


@pytest.mark.skipif(
    sys.platform == "win32" or os.geteuid() == 0, reason="needs POSIX permissions that bind the current user"
)
def test_local_script_ignores_unreadable_file_without_suffix(tmp_path: Path) -> None:
    (script := tmp_path / "unreadable").write_text("# /// script\n# dependencies = []\n# ///\n", encoding="utf-8")
    script.chmod(0o000)
    try:
        assert local_script(str(script)) is None
    finally:
        script.chmod(0o600)


@pytest.mark.parametrize(
    ("prepare", "cause"),
    [
        pytest.param(lambda _: None, FileNotFoundError, id="missing"),
        # opening a directory raises IsADirectoryError on POSIX and PermissionError on Windows
        pytest.param(lambda path: path.mkdir(), OSError, id="directory"),
        pytest.param(lambda path: path.write_bytes(b"print('caf\xe9')\n"), UnicodeDecodeError, id="not-utf-8"),
        pytest.param(lambda path: path.write_bytes(b"\xef\xbb"), UnicodeDecodeError, id="truncated-byte-order-mark"),
    ],
)
def test_read_script_metadata_reports_unreadable_path(
    tmp_path: Path, prepare: Callable[[Path], None], cause: type[Exception]
) -> None:
    prepare(script := tmp_path / "app.py")

    with pytest.raises(PipxError, match=r"^Unable to read script ") as error:
        read_script_metadata(script)
    assert isinstance(error.value.__cause__, cause)


def test_installable_script_reports_not_utf8_local_script(tmp_path: Path) -> None:
    (script := tmp_path / "latin1.py").write_bytes(b"# /// script\n# dependencies = []\n# ///\nprint('caf\xe9')\n")

    with (
        pytest.raises(PipxError, match=r"^Unable to read script ") as error,
        installable_script("latin1", str(script), ()),
    ):
        pass
    assert isinstance(error.value.__cause__, UnicodeDecodeError)


@pytest.mark.skipif(
    sys.platform == "win32" or os.geteuid() == 0, reason="needs POSIX permissions that bind the current user"
)
def test_installable_script_reports_unreadable_local_script(tmp_path: Path) -> None:
    (script := tmp_path / "unreadable.py").write_text("# /// script\n# dependencies = []\n# ///\n", encoding="utf-8")
    script.chmod(0o000)
    try:
        with (
            pytest.raises(PipxError, match=r"^Unable to read script ") as error,
            installable_script("unreadable", str(script), ()),
        ):
            pass
    finally:
        script.chmod(0o600)
    assert isinstance(error.value.__cause__, PermissionError)


@pytest.mark.usefixtures("pipx_temp_env")
def test_upgrade_local_script_records_its_resolved_path(inline_script: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.chdir(inline_script.parent)
    assert not run_pipx_cli(["install", inline_script.name])

    assert not run_pipx_cli(["install", "--upgrade", inline_script.name])

    assert PipxMetadata(CTX.venvs / "hello").main_package.package_or_url == str(inline_script.resolve())


@SKIP_IF_WINDOWS
@pytest.mark.usefixtures("pipx_temp_env")
def test_upgrade_local_script_preserves_a_symlink_app_name(
    inline_script: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.chdir(inline_script.parent)
    assert not run_pipx_cli(["install", inline_script.name])
    inline_script.symlink_to(inline_script.rename(inline_script.with_name("implementation.py")))

    assert not run_pipx_cli(["install", "--upgrade", inline_script.name])
    monkeypatch.chdir(inline_script.parent.parent)

    assert not run_pipx_cli(["upgrade", "hello"])
    assert PipxMetadata(CTX.venvs / "hello").main_package.package_or_url == str(inline_script.absolute())


@pytest.mark.usefixtures("pipx_temp_env")
def test_install_local_script_reports_not_utf8(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    (script := tmp_path / "latin1.py").write_bytes(b"# /// script\n# dependencies = []\n# ///\nprint('caf\xe9')\n")

    assert run_pipx_cli(["install", str(script)]) == 1
    assert f"Unable to read script {script.resolve()}:" in capsys.readouterr().err
    assert not (CTX.venvs / "latin1").exists()


@pytest.mark.usefixtures("pipx_temp_env")
def test_install_local_script_json_reports_not_utf8(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    (script := tmp_path / "latin1.py").write_bytes(b"# /// script\n# dependencies = []\n# ///\nprint('caf\xe9')\n")

    assert run_pipx_cli(["install", "--output", "json", str(script)]) == 1
    payload = json.loads(capsys.readouterr().out)
    assert (
        payload["status"],
        payload["errors"][0]["code"],
        f"Unable to read script {script.resolve()}:" in payload["errors"][0]["message"],
    ) == ("error", "package_install_failed", True)
