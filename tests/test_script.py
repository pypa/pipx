from __future__ import annotations

import traceback
from email.message import Message
from http.client import HTTPMessage, HTTPResponse
from typing import TYPE_CHECKING, Final
from urllib.error import URLError
from zipfile import ZipFile

import pytest

from harness import SKIP_IF_WINDOWS, run_pipx_cli
from pipx.redact import redact_url_credentials
from pipx.script import (
    ScriptMetadata,
    download_script,
    installable_script,
    is_script_spec,
    local_script,
    read_script_metadata,
    script_name_from_spec,
)
from pipx.util import PipxError

if TYPE_CHECKING:
    from pathlib import Path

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

    assert read_script_metadata(script) == ScriptMetadata(dependencies=(), requires_python=None)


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


@pytest.mark.parametrize("filename", [pytest.param("My_App.py", id="suffix"), pytest.param("My_App", id="no-suffix")])
@pytest.mark.parametrize(
    "directory",
    [
        pytest.param("scripts", id="plain"),
        pytest.param("scripts#123", id="hash"),
        pytest.param("Project #123", id="space-and-hash"),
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
    response.url = "https://example.invalid/app.py"
    return mocker.patch("pipx.script._open_url", return_value=response, autospec=True)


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
        length=None, **{"read.return_value": b"print('hi')\n", "headers.get_content_charset.return_value": "utf-8"}
    )

    download_script("https://example.invalid/app.py")

    assert urlopen.call_args.kwargs["timeout"] == 30


@pytest.mark.parametrize(
    "target",
    [
        pytest.param("http://example.invalid/tool.py", id="http"),
        pytest.param("ftp://example.invalid/tool.py", id="ftp"),
    ],
)
def test_download_script_rejects_a_downgraded_response(urlopen: MockType, target: str) -> None:
    urlopen.return_value.configure_mock(
        length=None,
        **{
            "url": target,
            "read.return_value": b"unused response",
            "headers.get_content_charset.return_value": "utf-8",
        },
    )

    with pytest.raises(PipxError) as error:
        download_script("https://example.invalid/tool.py")
    assert error.value.raw_message == (
        f"Script https://example.invalid/tool.py redirects to {target} over an insecure scheme;"
        " refusing to download it."
    )
    assert urlopen.return_value.read.call_count == 0


@pytest.mark.parametrize(
    ("url", "target"),
    [
        pytest.param("https://example.invalid/tool.py", "https://example.invalid/tool.py", id="direct-https"),
        pytest.param("https://example.invalid/tool.py", "https://example.invalid/tool-v2.py", id="https-to-https"),
        pytest.param("http://example.invalid/tool.py", "http://example.invalid/tool.py", id="direct-http"),
        pytest.param("http://example.invalid/tool.py", "https://example.invalid/tool.py", id="http-to-https"),
    ],
)
def test_download_script_allows_redirect_without_downgrade(urlopen: MockType, url: str, target: str) -> None:
    urlopen.return_value.configure_mock(
        length=None,
        **{
            "url": target,
            "read.return_value": b"print('ok')\n",
            "headers.get_content_charset.return_value": "utf-8",
        },
    )

    assert download_script(url) == "print('ok')\n"


@pytest.mark.parametrize(
    ("location", "reason"),
    [
        pytest.param("http://example.invalid/end.py", "over an insecure scheme", id="downgrade"),
        pytest.param("ftp://example.invalid/end.py", "over an insecure scheme", id="ftp"),
        pytest.param("https://placeholder@example.invalid/end.py", "must not contain credentials", id="userinfo"),
    ],
)
def test_download_script_checks_each_redirect_hop(
    mocker: MockerFixture, monkeypatch: pytest.MonkeyPatch, location: str, reason: str
) -> None:
    monkeypatch.setenv("no_proxy", "*")
    initial: Final[str] = "http://example.invalid/start.py"
    secure: Final[str] = "https://example.invalid/next.py"
    first: Final[MockType] = _http_reply(mocker, initial, location=secure)
    second: Final[MockType] = _http_reply(mocker, secure, location=location)
    open_http = mocker.patch("urllib.request.AbstractHTTPHandler.do_open", autospec=True, side_effect=[first, second])
    mocker.patch("urllib.request.FTPHandler.ftp_open", autospec=True, side_effect=AssertionError("unexpected FTP open"))

    with pytest.raises(PipxError, match=reason) as error:
        download_script(initial)

    assert ([call.args[2].full_url for call in open_http.call_args_list], second.close.call_count) == (
        [initial, secure],
        1,
    )
    assert "placeholder" not in str(error.value)


def _http_reply(mocker: MockerFixture, url: str, *, location: str | None) -> MockType:
    headers: Final[HTTPMessage] = HTTPMessage()
    if location is not None:
        headers["location"] = location
    response = mocker.create_autospec(
        HTTPResponse,
        instance=True,
        url=url,
        headers=headers,
        code=200 if location is None else 302,
        msg="OK" if location is None else "Found",
        length=0,
        **{"info.return_value": headers, "read.return_value": b"# example script\n"},
    )
    response.__enter__.return_value = response
    return response


@pytest.mark.parametrize("scheme", [pytest.param("http", id="upgrade"), pytest.param("https", id="stay-secure")])
def test_download_script_follows_redirects_to_https(
    mocker: MockerFixture, monkeypatch: pytest.MonkeyPatch, scheme: str
) -> None:
    monkeypatch.setenv("no_proxy", "*")
    initial: Final[str] = f"{scheme}://example.invalid/start.py"
    target: Final[str] = "https://example.invalid/end.py"
    opener = mocker.patch(
        "urllib.request.AbstractHTTPHandler.do_open",
        autospec=True,
        side_effect=[_http_reply(mocker, initial, location=target), _http_reply(mocker, target, location=None)],
    )

    assert (download_script(initial), [call.args[2].full_url for call in opener.call_args_list]) == (
        "# example script\n",
        [initial, target],
    )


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
    urlopen.return_value.configure_mock(
        length=None, **{"read.return_value": body, "headers.get_content_charset.return_value": charset}
    )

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
    urlopen: Final[MockType] = mocker.patch("pipx.script._open_url", side_effect=URLError("refused"), autospec=True)

    assert run_pipx_cli(["run", "ftp://alice:s3cr3t@localhost/tool.py"]) == 1

    assert urlopen.call_args.args[0] == "ftp://alice:s3cr3t@localhost/tool.py"
