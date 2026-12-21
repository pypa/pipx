from __future__ import annotations

import re
import sys
import traceback
from dataclasses import replace
from functools import partial
from itertools import chain
from pathlib import Path
from typing import TYPE_CHECKING, Final, NoReturn

import pytest

from harness import run_pipx_cli
from pipx.commands.run_uv import run_script_via_uv_run, run_via_uv_tool_run, translate_pip_args_for_uv
from pipx.constants import FetchPythonOptions
from pipx.options import (
    DEFAULT_BACKEND_OPTIONS,
    AppLookupOptions,
    CooldownOptions,
    RunInterpreterOptions,
    RunOptions,
)
from pipx.paths import CTX
from pipx.redact import redact_url_credentials
from pipx.subprocess_runner import exec_app
from pipx.util import PipxError

if TYPE_CHECKING:
    from pytest_mock import MockerFixture, MockType


@pytest.fixture
def fake_uv(mocker: MockerFixture) -> Path:
    binary: Final[Path] = Path("/opt/uv/bin/uv")
    mocker.patch("pipx.commands.run_uv.resolve_uv_binary", return_value=binary, autospec=True)
    return binary


_RUN_OPTIONS: Final[RunOptions] = RunOptions(
    app_args=[],
    dependencies=[],
    interpreter=RunInterpreterOptions(
        python="", python_args=[], python_flag_passed=False, fetch_python=FetchPythonOptions.NEVER
    ),
    lookup=AppLookupOptions(is_path=False, pypackages=False, no_path_check=False),
    pip_args=[],
    venv_args=[],
    verbose=False,
    use_cache=True,
    refresh=False,
    backend=DEFAULT_BACKEND_OPTIONS,
    cooldown=CooldownOptions(),
)


@pytest.fixture
def tool_run(mocker: MockerFixture) -> partial[NoReturn]:
    mocker.patch("pipx.commands.run_uv.which", autospec=True, return_value=None)
    return partial(run_via_uv_tool_run, "black", "black")


@pytest.fixture
def script_run(tmp_path: Path) -> partial[NoReturn]:
    (script := tmp_path / "demo.py").write_text("print('hi')\n")
    return partial(run_script_via_uv_run, script, tmp_path / "venv", script_dependencies=[])


@pytest.fixture
def exec_mock(mocker: MockerFixture) -> MockType:
    mocked_exec: Final[MockType] = mocker.create_autospec(exec_app, side_effect=RuntimeError("exec"))
    mocker.patch("pipx.commands.run_uv.exec_app", new=mocked_exec)
    return mocked_exec


@pytest.mark.parametrize(
    ("cooldown_days", "cooldown_args"),
    [
        pytest.param(None, [], id="unset"),
        pytest.param(7, ["--exclude-newer", "P7D"], id="seven-days"),
    ],
)
def test_run_via_uv_tool_run_basic(
    exec_mock: MockType,
    fake_uv: Path,
    tool_run: partial[NoReturn],
    cooldown_days: int | None,
    cooldown_args: list[str],
) -> None:
    with pytest.raises(RuntimeError, match="exec"):
        tool_run(
            replace(
                _RUN_OPTIONS,
                app_args=["--check"],
                interpreter=replace(_RUN_OPTIONS.interpreter, python="python3.12"),
                cooldown=CooldownOptions(cli_days=cooldown_days),
            )
        )

    assert exec_mock.call_args.args[0] == [
        str(fake_uv),
        "tool",
        "run",
        "--python",
        "python3.12",
        *cooldown_args,
        "--",
        "black",
        "--check",
    ]


@pytest.mark.usefixtures("tool_run")
def test_run_via_uv_tool_run_threads_spec_and_with(exec_mock: MockType, fake_uv: Path) -> None:
    with pytest.raises(RuntimeError, match="exec"):
        run_via_uv_tool_run(
            "rope",
            "git+https://example.com/rope.git",
            replace(
                _RUN_OPTIONS,
                dependencies=["rich", "click"],
                app_args=["--version"],
                interpreter=replace(_RUN_OPTIONS.interpreter, python="python3.12"),
                pip_args=["--index-url", "https://example.com/simple", "--pre"],
                use_cache=False,
                verbose=True,
            ),
        )

    assert exec_mock.call_args.args[0] == [
        str(fake_uv),
        "tool",
        "run",
        "--from",
        "git+https://example.com/rope.git",
        "--python",
        "python3.12",
        "--with",
        "rich",
        "--with",
        "click",
        "--no-cache",
        "--verbose",
        "--default-index",
        "https://example.com/simple",
        "--prerelease=allow",
        "--",
        "rope",
        "--version",
    ]


@pytest.mark.usefixtures("fake_uv")
def test_run_via_uv_tool_run_omits_from_when_app_matches_spec(exec_mock: MockType, tool_run: partial[NoReturn]) -> None:
    with pytest.raises(RuntimeError, match="exec"):
        tool_run(_RUN_OPTIONS)

    assert "--from" not in exec_mock.call_args.args[0]


@pytest.mark.usefixtures("fake_uv")
def test_run_via_uv_tool_run_refreshes_cache(exec_mock: MockType, tool_run: partial[NoReturn]) -> None:
    with pytest.raises(RuntimeError, match="exec"):
        tool_run(replace(_RUN_OPTIONS, refresh=True))

    assert "--refresh" in exec_mock.call_args.args[0]


@pytest.mark.parametrize(
    ("cooldown_days", "cooldown_args"),
    [
        pytest.param(None, [], id="unset"),
        pytest.param(7, ["--exclude-newer", "P7D"], id="seven-days"),
    ],
)
def test_run_script_via_uv_run_uses_uv_run_script(
    exec_mock: MockType,
    fake_uv: Path,
    script_run: partial[NoReturn],
    cooldown_days: int | None,
    cooldown_args: list[str],
) -> None:
    with pytest.raises(RuntimeError, match="exec"):
        script_run(
            replace(
                _RUN_OPTIONS,
                app_args=["--quiet"],
                interpreter=replace(_RUN_OPTIONS.interpreter, python="python3.12"),
                cooldown=CooldownOptions(cli_days=cooldown_days),
            )
        )

    assert exec_mock.call_args.args[0] == [
        str(fake_uv),
        "run",
        "--active",
        "--script",
        "--project",
        str(CTX.home),
        "--python",
        "python3.12",
        *cooldown_args,
        str(script_run.args[0]),
        "--quiet",
    ]


@pytest.mark.usefixtures("fake_uv")
def test_run_script_via_uv_run_refreshes_cache(exec_mock: MockType, script_run: partial[NoReturn]) -> None:
    with pytest.raises(RuntimeError, match="exec"):
        script_run(replace(_RUN_OPTIONS, refresh=True))

    assert "--refresh" in exec_mock.call_args.args[0]


@pytest.mark.parametrize(
    ("venv_arg", "expected"),
    [
        pytest.param(
            "--system-site-packages",
            "--system-site-packages is not supported by `pipx run` under the uv backend.\n",
            id="plain",
        ),
        pytest.param(
            "--prompt=http://u:s3cr3ttok@host/",
            f"{redact_url_credentials('--prompt=http://u:s3cr3ttok@host/')} is not supported",
            id="credentials-masked",
        ),
    ],
)
@pytest.mark.usefixtures("fake_uv", "exec_mock")
def test_run_via_uv_tool_run_rejects_venv_args(tool_run: partial[NoReturn], venv_arg: str, expected: str) -> None:
    with pytest.raises(PipxError) as error:
        tool_run(replace(_RUN_OPTIONS, venv_args=[venv_arg]))

    assert str(error.value).startswith(expected)


@pytest.mark.parametrize(
    ("package_or_url", "dependencies", "rejected"),
    [
        pytest.param("tool@stable", [], "tool@stable", id="package-ref"),
        pytest.param("tool", ["helper@stable"], "helper@stable", id="with-ref"),
        pytest.param("tool @ file:tool.whl", [], "tool @ file:tool.whl", id="relative-file-url"),
        pytest.param("tool", ["helper @ local wheel.whl"], "helper @ local wheel.whl", id="whitespace-in-reference"),
        pytest.param("tool", ["helper\u2003@stable"], "helper\u2003@stable", id="unicode-whitespace"),
        pytest.param("tool @ custom://example.org/pkg", [], "tool @ custom://example.org/pkg", id="unknown-scheme"),
    ],
)
@pytest.mark.usefixtures("fake_uv")
def test_run_via_uv_tool_run_rejects_relative_direct_reference(
    exec_mock: MockType, package_or_url: str, dependencies: list[str], rejected: str
) -> None:
    with pytest.raises(PipxError, match=re.escape(f"Expected an absolute URL in {rejected!r}.")):
        run_via_uv_tool_run("tool", package_or_url, replace(_RUN_OPTIONS, dependencies=dependencies))

    exec_mock.assert_not_called()


@pytest.mark.parametrize(
    ("source", "dependencies"),
    [pytest.param("{wheel}", [], id="from"), pytest.param("tool", ["{wheel}"], id="with")],
)
@pytest.mark.usefixtures("fake_uv")
def test_run_via_uv_tool_run_refuses_local_hash_paths(
    exec_mock: MockType, tmp_path: Path, source: str, dependencies: list[str]
) -> None:
    wheel: Final[Path] = tmp_path / "release #1" / "tool-1.0-py3-none-any.whl"
    wheel.parent.mkdir()
    wheel.touch()

    spec: Final[str] = wheel.as_uri()
    with pytest.raises(PipxError, match=r"Use\s+--backend pip"):
        run_via_uv_tool_run(
            "tool",
            source.format(wheel=spec),
            replace(_RUN_OPTIONS, dependencies=[item.format(wheel=spec) for item in dependencies]),
        )

    exec_mock.assert_not_called()


@pytest.mark.parametrize(
    ("spec", "expected"),
    [
        pytest.param("tool@1.0", "tool@1.0", id="version"),
        pytest.param("python@3.11", "python@3.11", id="interpreter"),
        pytest.param("tool@latest", "tool@latest", id="latest"),
        pytest.param("tool @ https://example.org/tool.whl", "tool @ https://example.org/tool.whl", id="named-url"),
        pytest.param("tool @ HTTPS://example.org/tool.whl", "tool @ https://example.org/tool.whl", id="scheme-case"),
    ],
)
@pytest.mark.usefixtures("fake_uv")
def test_run_via_uv_tool_run_preserves_explicit_source(exec_mock: MockType, spec: str, expected: str) -> None:
    with pytest.raises(RuntimeError, match="exec"):
        run_via_uv_tool_run("tool", spec, _RUN_OPTIONS)

    assert exec_mock.call_args.args[0][3:5] == ["--from", expected]


@pytest.mark.usefixtures("fake_uv")
def test_run_via_uv_tool_run_accepts_uppercase_localhost_file_url(exec_mock: MockType, tmp_path: Path) -> None:
    wheel_uri: Final[str] = (tmp_path / "tool-1.0-py3-none-any.whl").as_uri().replace("file://", "file://LOCALHOST", 1)
    spec: Final[str] = f"tool @ {wheel_uri}"

    with pytest.raises(RuntimeError, match="exec"):
        run_via_uv_tool_run("tool", spec, _RUN_OPTIONS)

    assert exec_mock.call_args.args[0][3:5] == ["--from", spec.replace("LOCALHOST", "localhost", 1)]


@pytest.mark.usefixtures("fake_uv")
def test_run_script_via_uv_run_rejects_schemeless_with(exec_mock: MockType, script_run: partial[NoReturn]) -> None:
    with pytest.raises(PipxError, match=r"Expected an absolute URL"):
        script_run(replace(_RUN_OPTIONS, dependencies=["helper@stable"]))

    exec_mock.assert_not_called()


@pytest.mark.parametrize(
    ("pip_args", "expected"),
    [
        pytest.param([], [], id="empty"),
        pytest.param(["-q"], [], id="strip-quiet-short"),
        pytest.param(["--quiet"], [], id="strip-quiet-long"),
        pytest.param(
            ["--index-url", "https://example.com/simple"],
            ["--default-index", "https://example.com/simple"],
            id="index-url",
        ),
        pytest.param(
            ["-i", "https://example.com/simple"],
            ["--default-index", "https://example.com/simple"],
            id="index-url-short",
        ),
        pytest.param(
            ["--extra-index-url", "https://other.example/simple"],
            ["--extra-index-url", "https://other.example/simple"],
            id="extra-index",
        ),
        pytest.param(["--pre"], ["--prerelease=allow"], id="pre-to-prerelease"),
        pytest.param(["--no-index"], ["--no-index"], id="no-index"),
        pytest.param(["--index-url", "team"], ["--default-index", "team"], id="configured-default"),
        pytest.param(
            ["-i", "team=https://packages.test"], ["--default-index", "team=https://packages.test"], id="named-url"
        ),
        pytest.param(
            ["--find-links=-wheels"], [f"--find-links={(Path.cwd() / '-wheels').as_uri()}"], id="attached-dash-path"
        ),
        pytest.param(["--find-links=file:///a,b"], ["--find-links=file:///a%2Cb"], id="file-url"),
        pytest.param(["--index-url=https://example.com"], ["--default-index=https://example.com"], id="equals-form"),
        pytest.param(["--no-binary", ":all:"], ["--no-binary"], id="no-binary-all"),
        pytest.param(
            ["--no-binary", "one,two"],
            ["--no-binary-package", "one", "--no-binary-package", "two"],
            id="no-binary-packages",
        ),
        pytest.param(["--no-binary=:none:"], [], id="no-binary-none"),
        pytest.param(["--only-binary", ":all:"], ["--no-build"], id="only-binary-all"),
        pytest.param(
            ["--only-binary=one,two"],
            ["--no-build-package", "one", "--no-build-package", "two"],
            id="only-binary-packages",
        ),
        pytest.param(
            ["--trusted-host", "packages.example"],
            ["--allow-insecure-host", "packages.example"],
            id="trusted-host",
        ),
        pytest.param(
            ["--trusted-host=packages.example"],
            ["--allow-insecure-host=packages.example"],
            id="trusted-host-equals",
        ),
    ],
)
def test_translate_pip_args_for_uv(pip_args: list[str], expected: list[str]) -> None:
    assert translate_pip_args_for_uv(pip_args) == expected


@pytest.mark.parametrize(
    ("pip_args", "expected_flag"),
    [
        pytest.param(["--find-links", "shared, wheels"], "--find-links", id="wheelhouse"),
        pytest.param(["-f", "shared, wheels"], "-f", id="short-wheelhouse"),
        pytest.param(["--extra-index-url", "shared, wheels"], "--extra-index-url", id="extra-index"),
        pytest.param(["-i", "shared, wheels"], "--default-index", id="default-index"),
    ],
)
def test_uv_receives_one_local_source(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, pip_args: list[str], expected_flag: str
) -> None:
    monkeypatch.chdir(tmp_path)
    assert translate_pip_args_for_uv(pip_args) == [expected_flag, (tmp_path / "shared, wheels").as_uri()]


@pytest.mark.parametrize(
    ("pip_args", "match"),
    [
        pytest.param(["--editable"], "is not supported", id="editable"),
        pytest.param(["-e"], "is not supported", id="editable-short"),
        pytest.param(
            ["--no-build-isolation"],
            "contains '--no-build-isolation', which has no",
            id="unknown-flag",
        ),
        pytest.param(["--no-deps"], "contains '--no-deps', which has no", id="no-deps"),
        pytest.param(["--no-binary="], "Invalid value", id="empty-no-binary"),
        pytest.param(
            ["--only-binary", "--pre", "--only-binary=:none:"],
            "Invalid value for '--only-binary'",
            id="option-as-value-before-reset",
        ),
        pytest.param(["--no-binary", "foo,--evil"], "Invalid value for '--no-binary'", id="option-after-comma"),
        pytest.param(["--only-binary", "foo,-q"], "Invalid value for '--only-binary'", id="short-option-after-comma"),
        pytest.param(["--no-binary", ":all:,--evil"], "Invalid value for '--no-binary'", id="option-after-all"),
        pytest.param(["--no-binary", "foo,bad name"], "Invalid value for '--no-binary'", id="invalid-name-after-comma"),
        pytest.param(["--index-url"], "Missing value", id="missing-value"),
        pytest.param(["--find-links", "--no-index"], "Missing value for '--find-links'", id="source-missing-value"),
        pytest.param(["--trusted-host", "-q"], "Missing value for '--trusted-host'", id="host-missing-value"),
        pytest.param(["-i="], "is empty", id="empty-index"),
        pytest.param(
            ["--find-links", "~pipx-no-such-user/wheels"],
            "Cannot resolve the source path",
            marks=pytest.mark.skipif(sys.platform == "win32", reason="POSIX account lookup"),
            id="unknown-user",
        ),
        pytest.param(["--extra-index-url", "https://[example"], "Invalid URL", id="invalid-url"),
        pytest.param(["-f", "https://example.test/page?a,b"], "single location", id="remote-list"),
        pytest.param(["--trusted-host", "one two"], "one host", id="multiple-hosts"),
    ],
)
def test_translate_pip_args_for_uv_errors(pip_args: list[str], match: str) -> None:
    with pytest.raises(PipxError, match=match):
        translate_pip_args_for_uv(pip_args)


def test_translate_pip_args_for_uv_rejection_hides_url_credentials() -> None:
    proxy: Final[str] = "--proxy=http://u:s3cr3ttok@proxy:3128"

    with pytest.raises(PipxError) as error:
        translate_pip_args_for_uv([proxy])

    assert str(error.value).startswith(f"--pip-args contains {redact_url_credentials(proxy)!r}, which has no")


def test_invalid_binary_value_hides_url_credentials() -> None:
    value: Final[str] = "--index-url=https://user:password@packages.example/simple"
    with pytest.raises(PipxError) as error:
        translate_pip_args_for_uv(["--only-binary", value])

    assert "user:password" not in "".join(traceback.format_exception(error.value))
    assert " ".join(str(error.value).split()) == (
        "Invalid value for '--only-binary' in --pip-args: '--index-url=https://****:****@packages.example/simple'."
    )


@pytest.mark.parametrize(
    ("route", "uv_subcommand"),
    [pytest.param("tool", "tool", id="tool"), pytest.param("script", "run", id="script")],
)
@pytest.mark.usefixtures("fake_uv")
def test_run_cli_format_control_reset(exec_mock: MockType, tmp_path: Path, route: str, uv_subcommand: str) -> None:
    script = tmp_path / "demo.py"
    script.write_text("# /// script\n# dependencies = []\n# ///\nprint('hi')\n", encoding="utf-8")
    app_args = {
        "script": [str(script)],
        "tool": ["--spec", f"demo @ {(tmp_path / 'demo-1.0.tar.gz').as_uri()}", "demo"],
    }[route]
    with pytest.raises(RuntimeError, match="exec"):
        run_pipx_cli([
            "run",
            "--backend",
            "uv",
            "--pip-args=--only-binary=:all: --only-binary=:none:",
            *app_args,
        ])

    command = exec_mock.call_args.args[0]
    assert command[1] == uv_subcommand
    assert "--no-build" not in command


@pytest.mark.parametrize(("flag", "uv_flag"), [("--only-binary", "--no-build"), ("--no-binary", "--no-binary")])
@pytest.mark.parametrize(
    ("values", "packages"),
    [
        pytest.param([":all:", ":none:"], [], id="reset-all"),
        pytest.param(["one,two", ":none:"], [], id="reset-packages"),
        pytest.param(["one", ":none:", "two"], ["two"], id="restrict-after-reset"),
        pytest.param(["one", "two"], ["one", "two"], id="accumulate"),
        pytest.param(["one", "one"], ["one"], id="deduplicate"),
        pytest.param(["one,:none:,two"], ["two"], id="reset-in-list"),
        pytest.param([":all:,:none:,two"], ["two"], id="all-reset-in-list"),
        pytest.param([":all:,:none:,one,:all:,:none:,two"], ["two"], id="last-all-in-list"),
    ],
)
def test_translate_format_control_state(flag: str, uv_flag: str, values: list[str], packages: list[str]) -> None:
    expected = list(chain.from_iterable((f"{uv_flag}-package", package) for package in packages))
    assert translate_pip_args_for_uv([f"{flag}={value}" for value in values]) == expected


@pytest.mark.parametrize(
    ("pip_args", "expected"),
    [
        pytest.param(
            ["--no-binary", ":all:", "--only-binary", ":all:"],
            ["--no-build"],
            id="opposite-all-wins",
        ),
        pytest.param(
            ["--only-binary=:all:", "--no-binary=:all:", "--no-binary=:none:"],
            [],
            id="opposite-all-clears-earlier",
        ),
        pytest.param(
            ["--only-binary=Foo_Bar", "--no-binary=foo.bar"],
            ["--no-binary-package", "foo-bar"],
            id="opposite-package-wins",
        ),
        pytest.param(
            ["--no-binary=one", "--only-binary=two", "--only-binary=:none:"],
            ["--no-binary-package", "one"],
            id="reset-preserves-opposite",
        ),
        pytest.param(
            ["--only-binary", ":all:", "--pre", "--find-links", "some path", "--only-binary", ":none:"],
            ["--prerelease=allow", "--find-links", (Path.cwd() / "some path").as_uri()],
            id="split-reset-preserves-other-options",
        ),
        pytest.param(
            ["--only-binary=one,:all:,two"],
            ["--no-build"],
            id="all-in-list",
        ),
    ],
)
def test_translate_format_control_interactions(pip_args: list[str], expected: list[str]) -> None:
    assert translate_pip_args_for_uv(pip_args) == expected
