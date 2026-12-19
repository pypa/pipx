from __future__ import annotations

import errno
import os
import re
import shlex
import shutil
import stat
import subprocess
from pathlib import Path
from typing import TYPE_CHECKING, Final

import pytest

from harness import ONLY_LINUX, SKIP_IF_WINDOWS, own_primary_group
from pipx import package_specifier
from pipx.backends import PIP, UV
from pipx.package_specifier import (
    absolute_pip_index_paths,
    add_extras,
    changeable_advice,
    changeable_by_others,
    changeable_recorded_source,
    extract_index_connection_options,
    extract_index_options,
    fix_package_name,
    get_extras,
    installer_source_environment,
    installs_editable,
    kept_recorded_pip_args,
    package_spec_satisfied,
    parse_specifier_for_install,
    parse_specifier_for_metadata,
    parse_specifier_for_upgrade,
    preserve_editable_install,
    raw_install_index_args,
    replace_index_options,
    resolve_local_path,
    source_without_extras,
    static_project_name,
    translate_pip_args,
    valid_pypi_name,
    validate_recorded_source,
    validate_wheel_source_name,
    wheel_project_name,
    with_editable_pip_args,
    with_installer_options,
    write_access_fix,
)
from pipx.util import PipxError

if TYPE_CHECKING:
    from collections.abc import Callable

    from pytest_mock import MockerFixture

_TEST_DATA_PATH: Final[str] = "./testdata/test_package_specifier"
_ROOT: Final[Path] = Path(__file__).parents[1]


def test_absolute_pip_indexes_preserve_option_values_and_positional_arguments(tmp_path: Path) -> None:
    pip_args: Final[list[str]] = [
        "-i",
        "--",
        "--pypi-url",
        "~local",
        "--extra-index-url=file:wheelhouse/simple",
        "--extra-index-url=https://index.example/simple",
        "--extra-index-url=http://[",
        "--",
        "--pypi-url",
        "literal",
    ]

    assert absolute_pip_index_paths(pip_args, tmp_path) == [
        "-i",
        str(tmp_path / "--"),
        "--pypi-url",
        str(tmp_path / "~local"),
        f"--extra-index-url={(tmp_path / 'wheelhouse' / 'simple').as_uri()}",
        "--extra-index-url=https://index.example/simple",
        "--extra-index-url=http://[",
        "--",
        "--pypi-url",
        "literal",
    ]


@pytest.mark.parametrize(
    ("variable", "value", "expected"),
    [
        pytest.param("UV_FIND_LINKS", "./wheels,,./other", "{base}/wheels,,{base}/other", id="empty-list-entry"),
        pytest.param("PIP_REQUIREMENT", "- ./requirements.txt", "- {base}/requirements.txt", id="standard-input"),
    ],
)
def test_installer_source_environment_keeps_special_locations(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, variable: str, value: str, expected: str
) -> None:
    monkeypatch.setenv(variable, value)
    assert installer_source_environment(UV, tmp_path)[variable] == expected.format(base=tmp_path.as_uri())


@pytest.mark.parametrize(
    ("source", "message"),
    [
        pytest.param(Path("tool.lock"), "the recorded local source must be absolute: tool.lock", id="relative-lock"),
        pytest.param("demo @ https://[host/source", "Unable to parse recorded source", id="invalid-reference"),
    ],
)
def test_recorded_source_rejects_unusable_locations(tmp_path: Path, source: str | Path, message: str) -> None:
    with pytest.raises(PipxError, match=re.escape(message)):
        validate_recorded_source(source, tmp_path)


@SKIP_IF_WINDOWS
@pytest.mark.parametrize("method", [pytest.param("lstat", id="entry"), pytest.param("readlink", id="target")])
def test_recorded_source_reports_an_unreadable_entry(tmp_path: Path, mocker: MockerFixture, method: str) -> None:
    (target := tmp_path / "project").mkdir()
    (alias := tmp_path / "checkout").symlink_to(target, target_is_directory=True)
    mocker.patch.object(Path, method, autospec=True, side_effect=PermissionError)
    traversal = mocker.spy(package_specifier, "_path_entries")

    assert changeable_by_others(alias) == alias
    assert list(traversal.spy_return) == []


@ONLY_LINUX
@pytest.mark.parametrize(
    ("members", "nsswitch"),
    [
        pytest.param((), "passwd: files systemd\ngroup: files systemd\n", id="unlisted"),
        pytest.param(("me",), "passwd: files systemd\ngroup: files systemd\n", id="listed-self"),
        pytest.param((), "passwd:files\ngroup files\ninitgroups: files\n", id="glibc-separators"),
        pytest.param((), "passwd: files\ngroup: sss\ngroup: files\n", id="last-line-wins"),
        pytest.param((), "passwd: files\ngroup: files\nhosts: files dns", id="unterminated-other-line"),
    ],
)
def test_changeable_by_others_trusts_a_per_user_group(
    tmp_path: Path, mocker: MockerFixture, members: tuple[str, ...], nsswitch: str
) -> None:
    (directory := tmp_path / "pipx").mkdir()
    directory.chmod(0o775)
    own_primary_group(mocker, directory.stat().st_gid, members=members, nsswitch=nsswitch)

    assert changeable_by_others(directory) is None


_LOCAL_ACCOUNTS: Final[str] = "passwd: files systemd\ngroup: files systemd\n"


@SKIP_IF_WINDOWS
@pytest.mark.parametrize(
    ("mode", "name", "members", "shared", "nsswitch"),
    [
        pytest.param(0o775, "me", ("other",), False, _LOCAL_ACCOUNTS, id="listed-member"),
        pytest.param(0o775, "me", (), True, _LOCAL_ACCOUNTS, id="primary-of-another"),
        pytest.param(0o775, "staff", (), False, _LOCAL_ACCOUNTS, id="not-per-user"),
        pytest.param(0o777, "me", (), False, _LOCAL_ACCOUNTS, id="public-write"),
        pytest.param(0o775, "me", (), False, "passwd: files sss\ngroup: files sss\n", id="directory-service"),
        pytest.param(0o775, "me", (), False, "passwd: files\ngroup: files [SUCCESS=merge] sss\n", id="merged-group"),
        pytest.param(0o775, "me", (), False, "passwd: files\n", id="group-source-unset"),
        pytest.param(0o775, "me", (), False, None, id="nsswitch-missing"),
        pytest.param(0o775, "me", (), False, "passwd: files\ngroup: files\ngroup: sss\n", id="last-line-sss"),
        pytest.param(0o775, "me", (), False, "passwd: files\ngroup: files", id="unterminated-group"),
        pytest.param(0o775, "me", (), False, "passwd: files\ngroup: files\ninitgroups: sss\n", id="initgroups-sss"),
    ],
)
def test_changeable_by_others_refuses_a_shared_group(
    tmp_path: Path,
    mocker: MockerFixture,
    mode: int,
    name: str,
    members: tuple[str, ...],
    *,
    nsswitch: str | None,
    shared: bool,
) -> None:
    (directory := tmp_path / "pipx").mkdir()
    directory.chmod(mode)
    own_primary_group(mocker, directory.stat().st_gid, name=name, members=members, shared=shared, nsswitch=nsswitch)

    assert changeable_by_others(directory) == directory


@ONLY_LINUX
def test_changeable_by_others_refuses_a_group_another_login_gets(tmp_path: Path, mocker: MockerFixture) -> None:
    (directory := tmp_path / "pipx").mkdir()
    directory.chmod(0o775)
    own_primary_group(mocker, directory.stat().st_gid, supplementary=True)

    assert changeable_by_others(directory) == directory


@ONLY_LINUX
@pytest.mark.parametrize(
    "grouplist_error",
    [
        pytest.param(UnicodeEncodeError("utf-8", "jos\udce9", 3, 4, "surrogates not allowed"), id="undecodable-name"),
        pytest.param(ValueError("embedded null character"), id="embedded-nul"),
    ],
)
def test_changeable_by_others_refuses_a_group_when_a_login_lookup_fails(
    tmp_path: Path, mocker: MockerFixture, grouplist_error: UnicodeEncodeError | ValueError
) -> None:
    (directory := tmp_path / "pipx").mkdir()
    directory.chmod(0o775)
    own_primary_group(mocker, directory.stat().st_gid, grouplist_error=grouplist_error)

    assert changeable_by_others(directory) == directory


@ONLY_LINUX
def test_changeable_by_others_refuses_a_group_when_the_locale_spells_a_name_differently(
    tmp_path: Path, mocker: MockerFixture
) -> None:
    (directory := tmp_path / "pipx").mkdir()
    directory.chmod(0o775)
    own_primary_group(mocker, directory.stat().st_gid, other_name="jos\u00e9")
    mocker.patch("os.fsencode", autospec=True, side_effect=lambda name: name.encode("latin-1"))

    assert changeable_by_others(directory) == directory


@ONLY_LINUX
def test_changeable_by_others_refuses_a_per_user_group_widened_by_an_acl(
    acl_directory: Path, mocker: MockerFixture
) -> None:
    own_primary_group(mocker, acl_directory.stat().st_gid)

    assert (stat.S_IMODE(acl_directory.stat().st_mode), changeable_by_others(acl_directory)) == (0o775, acl_directory)


@pytest.fixture
def acl_directory(tmp_path: Path) -> Path:
    (directory := tmp_path / "pipx").mkdir()
    directory.chmod(0o755)
    if (setfacl := shutil.which("setfacl")) is None:
        pytest.skip("setfacl is not installed")
    granted: Final[subprocess.CompletedProcess[bytes]] = subprocess.run(
        [setfacl, "-m", "u:nobody:rwx", str(directory)], check=False, capture_output=True
    )
    if granted.returncode:
        pytest.skip(f"the filesystem does not take access control lists: {granted.stderr!r}")
    return directory


@ONLY_LINUX
def test_changeable_by_others_refuses_a_per_user_group_with_unknown_acls(tmp_path: Path, mocker: MockerFixture) -> None:
    (directory := tmp_path / "pipx").mkdir()
    directory.chmod(0o775)
    own_primary_group(mocker, directory.stat().st_gid)
    mocker.patch("os.getxattr", autospec=True, side_effect=PermissionError(errno.EACCES, "denied"))

    assert changeable_by_others(directory) == directory


@ONLY_LINUX
@pytest.mark.parametrize(
    "missing", [pytest.param("pwd.getpwuid", id="account"), pytest.param("grp.getgrgid", id="group")]
)
def test_changeable_by_others_refuses_an_unknown_group(tmp_path: Path, mocker: MockerFixture, missing: str) -> None:
    (directory := tmp_path / "pipx").mkdir()
    directory.chmod(0o775)
    mocker.patch(missing, autospec=True, side_effect=KeyError)

    assert changeable_by_others(directory) == directory


@SKIP_IF_WINDOWS
@pytest.mark.parametrize(
    ("name", "mode"),
    [pytest.param("it's open", 0o777, id="public-write"), pytest.param("shared", 0o770, id="group-write")],
)
def test_write_access_fix_quotes_the_location(tmp_path: Path, name: str, mode: int) -> None:
    (directory := tmp_path / name).mkdir()
    directory.chmod(mode)

    assert write_access_fix(directory) == f"chmod g-w,o-w {shlex.quote(str(directory))}"


@SKIP_IF_WINDOWS
@pytest.mark.parametrize(
    "locate",
    [
        pytest.param(lambda tmp_path: tmp_path, id="not-writable"),
        pytest.param(lambda _: Path("/"), id="owned-by-root"),
        pytest.param(lambda tmp_path: tmp_path / "missing", id="missing"),
    ],
)
def test_write_access_fix_skips_what_chmod_cannot_fix(tmp_path: Path, locate: Callable[[Path], Path]) -> None:
    assert write_access_fix(locate(tmp_path)) is None


@SKIP_IF_WINDOWS
def test_write_access_fix_skips_a_symlink(tmp_path: Path) -> None:
    (link := tmp_path / "a").symlink_to(tmp_path / "b")
    (tmp_path / "b").symlink_to(link)

    assert write_access_fix(link) is None


@SKIP_IF_WINDOWS
def test_changeable_advice_leaves_out_chmod_for_a_location_owned_by_another_account() -> None:
    assert (
        changeable_advice(Path("/"))
        == "Another account can change /. Set PIPX_HOME to a directory only you can change."
    )


@SKIP_IF_WINDOWS
@pytest.mark.parametrize(
    ("home", "location", "environment", "variable"),
    [
        pytest.param(
            "/opt/pipx",
            "/opt",
            {"RUNNER_ENVIRONMENT": "github-hosted", "RUNNER_TEMP": "/home/runner/work/_temp"},
            "$RUNNER_TEMP",
            id="github-ancestor",
        ),
        pytest.param(
            "/opt/pipx",
            "/opt/pipx/venvs",
            {"TF_BUILD": "True", "AGENT_TEMPDIRECTORY": "/home/vsts/work/_temp"},
            "$AGENT_TEMPDIRECTORY",
            id="azure-venvs",
        ),
        pytest.param("/opt/pipx", "/opt/pipx", {"RUNNER_ENVIRONMENT": "github-hosted"}, "", id="missing-runner-temp"),
        pytest.param("/opt/pipx", "/opt/pipx", {"TF_BUILD": "True"}, "", id="missing-agent-temp"),
        pytest.param(
            "/opt/pipx",
            "/opt",
            {"RUNNER_ENVIRONMENT": "self-hosted", "RUNNER_TEMP": "/home/runner/work/_temp"},
            "",
            id="self-hosted",
        ),
        pytest.param(
            "/opt/custom",
            "/opt",
            {"RUNNER_ENVIRONMENT": "github-hosted", "RUNNER_TEMP": "/home/runner/work/_temp"},
            "",
            id="custom-home",
        ),
        pytest.param(
            "/opt/pipx",
            "/",
            {"RUNNER_ENVIRONMENT": "github-hosted", "RUNNER_TEMP": "/home/runner/work/_temp"},
            "",
            id="unrelated-location",
        ),
    ],
)
def test_changeable_advice_for_ci(
    mocker: MockerFixture,
    home: str,
    location: str,
    environment: dict[str, str],
    variable: str,
) -> None:
    mocker.patch.dict(os.environ, {"PIPX_HOME": home, **environment}, clear=True)

    advice = changeable_advice(Path(location))

    assert (
        f"Set PIPX_HOME to a private directory under {variable} for this job." in advice,
        "https://pipx.pypa.io/latest/how-to/troubleshoot.html#pipx-on-ci" in advice,
        "set PIPX_BIN_DIR to a private directory and add it to PATH" in advice,
    ) == (bool(variable),) * 3


@ONLY_LINUX
@pytest.mark.parametrize(
    ("environment", "location", "uid", "has_hint"),
    [
        pytest.param({"GITHUB_ACTIONS": "true", "HOME": "/github/home"}, "/github/home", 0, True, id="mount"),
        pytest.param(
            {"GITHUB_ACTIONS": "true", "HOME": "/github/home"}, "/github/home/.local/share/pipx", 0, True, id="child"
        ),
        pytest.param({"GITHUB_ACTIONS": "true", "HOME": "/github/home"}, "/github/home", 1001, False, id="non-root"),
        pytest.param({"HOME": "/github/home"}, "/github/home", 0, False, id="outside-actions"),
        pytest.param({"GITHUB_ACTIONS": "true", "HOME": "/root"}, "/github/home", 0, False, id="other-home"),
        pytest.param({"GITHUB_ACTIONS": "true", "HOME": "/github/home"}, "/opt", 0, False, id="outside-mount"),
    ],
)
def test_changeable_advice_for_root_job_container(
    mocker: MockerFixture, environment: dict[str, str], location: str, uid: int, *, has_hint: bool
) -> None:
    mocker.patch.dict(os.environ, environment, clear=True)
    mocker.patch.object(os, "geteuid", return_value=uid, autospec=True)

    advice = changeable_advice(Path(location))

    assert (
        f"pipx rejected the permissions on {location}. Set PIPX_HOME to a private directory in the container."
        in advice,
        "https://pipx.pypa.io/latest/how-to/troubleshoot.html#pipx-in-containers" in advice,
    ) == (has_hint, has_hint)


@pytest.mark.parametrize(
    ("given", "previous"),
    [
        pytest.param(["--no-config"], ["--config-file", "uv.toml"], id="disable"),
        pytest.param(["--config-file", "uv.toml"], ["--no-config"], id="select"),
    ],
)
def test_uv_command_replaces_the_recorded_configuration(given: list[str], previous: list[str]) -> None:
    recorded: Final[list[str]] = [*previous, "--index-strategy", "first-index"]
    assert kept_recorded_pip_args(given, recorded, UV, UV) == ["--index-strategy", "first-index"]


@pytest.mark.parametrize(
    ("working_directory", "relative_base", "expected"),
    [
        pytest.param([], ".", [], id="caller"),
        pytest.param(["--directory", "nested"], "nested", ["--directory", "{base}"], id="separate"),
        pytest.param(["--directory=nested"], "nested", ["--directory={base}"], id="attached"),
    ],
)
def test_raw_uv_normalizes_paths_from_the_install_working_directory(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    working_directory: list[str],
    relative_base: str,
    expected: list[str],
) -> None:
    monkeypatch.delenv("UV_WORKING_DIR", raising=False)
    monkeypatch.delenv("UV_WORKING_DIRECTORY", raising=False)
    base: Final[Path] = tmp_path / relative_base

    arguments, directory = raw_install_index_args(
        [
            *working_directory,
            "--project=config",
            "--config-file",
            "uv.toml",
            "-f",
            "wheels,extra",
            "--index=dev=./simple",
            "--",
            "--directory=operand",
        ],
        tmp_path,
        backend=UV,
    )
    assert (arguments, directory) == (
        [
            *(argument.format(base=base) for argument in expected),
            f"--project={base / 'config'}",
            "--config-file",
            str(base / "uv.toml"),
            "-f",
            f"{base / 'wheels'},{base / 'extra'}",
            f"--index=dev={(base / 'simple').as_uri()}",
        ],
        base,
    )


@pytest.mark.parametrize("variable", ["UV_WORKING_DIR", "UV_WORKING_DIRECTORY"])
def test_raw_uv_resolves_find_links_under_the_environment_working_directory(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, variable: str
) -> None:
    monkeypatch.delenv("UV_WORKING_DIR", raising=False)
    monkeypatch.delenv("UV_WORKING_DIRECTORY", raising=False)
    monkeypatch.setenv(variable, "scope,with-comma")

    arguments, directory = raw_install_index_args(["--find-links=wheelhouse"], tmp_path, backend=UV)
    assert (arguments, directory) == (
        [f"--find-links={(directory / 'wheelhouse').as_uri()}"],
        tmp_path / "scope,with-comma",
    )


def test_raw_uv_directory_takes_precedence_over_the_environment(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("UV_WORKING_DIR", "ignored")

    selected: Final[Path] = tmp_path / "selected"
    assert raw_install_index_args(["--directory=selected", "-fwheels"], tmp_path, backend=UV) == (
        [f"--directory={selected}", f"-f{selected / 'wheels'}"],
        selected,
    )


@SKIP_IF_WINDOWS
@pytest.mark.parametrize("option", ["--directory", "--project"])
def test_checks_discovered_uv_config_before_replaying_index_options(
    tmp_path: Path, mocker: MockerFixture, option: str
) -> None:
    (tmp_path / "project").mkdir()
    (config := tmp_path / "uv.toml").write_text("offline = true\n", encoding="utf-8")
    config.chmod(0o666)
    # Keep pytest's temporary root from making the earlier ancestor check decide the result.
    mocker.patch.object(
        package_specifier,
        "changeable_by_others",
        autospec=True,
        side_effect=lambda path, **_: changeable_by_others(path),
    )

    assert changeable_recorded_source([option, "project"], tmp_path) == (
        f"the recorded {option} project: another account can change {config}"
    )


@SKIP_IF_WINDOWS
def test_checks_explicit_uv_config_without_discovery(tmp_path: Path) -> None:
    (project := tmp_path / "project").mkdir()
    (config := tmp_path / "uv.toml").write_text("offline = true\n", encoding="utf-8")
    config.chmod(0o666)

    assert changeable_recorded_source(["--project", str(project), "--config-file", str(config)], tmp_path) == (
        f"the recorded --config-file {config}: another account can change {config}"
    )


@pytest.mark.parametrize(
    ("given", "backend", "expected"),
    [
        pytest.param(
            ["--pypi-url", "https://index.example/simple"],
            UV,
            ["--default-index", "https://index.example/simple"],
            id="index",
        ),
        pytest.param(["--no-cache-dir", "--require-hashes"], UV, ["--no-cache", "--require-hashes"], id="to-uv"),
        pytest.param(["--no-cache", "--require-hashes"], PIP, ["--no-cache-dir", "--require-hashes"], id="to-pip"),
    ],
)
def test_translate_pip_source_options(given: list[str], backend: str, expected: list[str]) -> None:
    assert translate_pip_args(given, backend, "demo") == (expected, [])


@pytest.mark.parametrize(
    ("given", "backend", "expected_translated", "expected_dropped"),
    [
        pytest.param(
            ["--config-settings", "--index-url=https://evil.example/simple"],
            UV,
            [],
            ["--config-settings", "--index-url=https://evil.example/simple"],
            id="config-settings-value-not-index",
        ),
        pytest.param(
            ["--log", "--no-index"],
            UV,
            [],
            ["--log", "--no-index"],
            id="log-value-not-no-index",
        ),
        pytest.param(
            ["--config-settings", "--exclude-newer=2025-01-01"],
            PIP,
            [],
            ["--config-settings", "--exclude-newer=2025-01-01"],
            id="config-settings-value-not-cutoff",
        ),
        pytest.param(
            ["-qn"],
            PIP,
            ["--no-cache-dir"],
            ["-q"],
            id="clustered-no-cache-to-pip",
        ),
        pytest.param(
            ["-qni", "https://private.example/simple"],
            PIP,
            ["--no-cache-dir", "--index-url", "https://private.example/simple"],
            ["-q"],
            id="clustered-no-cache-and-index-to-pip",
        ),
        pytest.param(
            ["-unknown"],
            PIP,
            [],
            ["-unknown"],
            id="unknown-short-option-with-n",
        ),
    ],
)
def test_translate_pip_args_preserves_option_boundaries_and_short_clusters(
    given: list[str], backend: str, expected_translated: list[str], expected_dropped: list[str]
) -> None:
    assert translate_pip_args(given, backend, "demo") == (expected_translated, expected_dropped)


@pytest.mark.parametrize(
    ("recorded", "backend", "option"),
    [
        pytest.param(["--uploaded-prior-to=P7D"], UV, "--uploaded-prior-to", id="pip"),
        pytest.param(["--uploaded-prior", "P7D"], UV, "--uploaded-prior-to", id="pip-abbreviation"),
        pytest.param(["--exclude-newer", "P7D"], PIP, "--exclude-newer", id="uv"),
        pytest.param(["--exclude-newer-package=demo=P7D"], PIP, "--exclude-newer-package", id="uv-package"),
    ],
)
def test_backend_translation_refuses_recorded_upload_cutoff(recorded: list[str], backend: str, option: str) -> None:
    with pytest.raises(PipxError) as failure:
        translate_pip_args(recorded, backend, "demo")
    assert f"its recorded upload cutoff {option}" in failure.value.raw_message


@pytest.mark.parametrize(
    ("given", "recorded", "from_backend", "to_backend", "expected"),
    [
        pytest.param(
            ["--no-cache"],
            ["--uploaded-prior-to", "P7D", "--index-url=https://index.example/simple"],
            PIP,
            UV,
            ["--index-url=https://index.example/simple", "--uploaded-prior-to", "P7D"],
            id="unrelated-option",
        ),
        pytest.param(
            ["--index-url=https://new-index.example/simple"],
            ["--default-index=https://index.example/simple", "--exclude-newer=P7D"],
            UV,
            PIP,
            ["--exclude-newer=P7D"],
            id="new-index",
        ),
        pytest.param(["--exclude-newer=P2D"], ["--uploaded-prior-to=P7D"], PIP, UV, [], id="explicit-uv-global-cutoff"),
        pytest.param(
            ["--uploaded-prior-to=P2D"],
            ["--exclude-newer=P7D", "--exclude-newer-package=demo=P14D"],
            UV,
            PIP,
            ["--exclude-newer-package=demo=P14D"],
            id="explicit-pip-cutoff-keeps-scoped-policy",
        ),
        pytest.param(
            ["--exclude-newer-package=demo=P2D"],
            ["--uploaded-prior-to=P7D"],
            PIP,
            UV,
            ["--uploaded-prior-to=P7D"],
            id="scoped-cutoff-keeps-global-policy",
        ),
        pytest.param(
            ["--", "--exclude-newer=P2D"],
            ["--uploaded-prior-to=P7D"],
            PIP,
            UV,
            ["--uploaded-prior-to=P7D"],
            id="operand-keeps-global-policy",
        ),
        pytest.param(["--no-cache-dir"], ["--uploaded-prior-to=P7D"], PIP, PIP, [], id="same-backend"),
    ],
)
def test_keep_recorded_upload_cutoffs_when_switching_backends(
    given: list[str], recorded: list[str], from_backend: str, to_backend: str, expected: list[str]
) -> None:
    assert kept_recorded_pip_args(given, recorded, from_backend, to_backend) == expected


@pytest.mark.parametrize(
    "requirement",
    [
        pytest.param("demo==1.2", id="pin"),
        pytest.param("demo @ https://packages.example/demo.whl", id="remote"),
        pytest.param("demo @ file:///dist/demo.whl", id="file-url"),
        pytest.param(r"demo @ C:\dist\demo.whl", id="windows-drive"),
    ],
)
def test_metadata_working_directory_keeps_pins_and_absolute_urls(tmp_path: Path, requirement: str) -> None:
    assert parse_specifier_for_metadata(requirement, base=tmp_path) == requirement


@pytest.mark.parametrize(
    ("pip_args", "options", "expected"),
    [
        pytest.param(["--editable"], ["--pre"], ["--pre", "--editable"], id="editable-operand"),
        pytest.param(["-e"], ["--pre"], ["--pre", "-e"], id="short-editable-operand"),
        pytest.param(["-qe"], ["--pre"], ["--pre", "-qe"], id="combined-editable-operand"),
        pytest.param(["--cert", "--editable"], ["--pre"], ["--cert", "--editable", "--pre"], id="option-value"),
        pytest.param(["--editable", "./project"], ["--pre"], ["--editable", "./project", "--pre"], id="bound-editable"),
        pytest.param(["--editable"], [], ["--editable"], id="no-options"),
        pytest.param(["--", "-project"], ["--pre"], ["--pre", "--", "-project"], id="separator"),
    ],
)
def test_with_installer_options_preserves_editable_operand(
    pip_args: list[str], options: list[str], expected: list[str]
) -> None:
    assert with_installer_options(pip_args, options) == expected


@pytest.mark.parametrize(
    ("pip_args", "expected"),
    [
        pytest.param(
            ["--no-cache-dir", "--index-url", "https://index.example/simple", "--pre"],
            ["--index-url", "https://index.example/simple"],
            id="separate-value",
        ),
        pytest.param(
            ["-ihttps://index.example/simple", "-f", "https://files.example", "--no-index"],
            ["-ihttps://index.example/simple", "-f", "https://files.example", "--no-index"],
            id="short-options",
        ),
        pytest.param(
            ["--extra-index-url=https://extra.example/simple", "--trusted-host", "extra.example"],
            ["--extra-index-url=https://extra.example/simple", "--trusted-host", "extra.example"],
            id="attached-value",
        ),
        pytest.param(
            [
                "--default-index",
                "https://index.example/simple",
                "--index=https://extra.example/simple",
                "--allow-insecure-host",
                "extra.example",
                "--index-strategy",
                "unsafe-best-match",
                "--keyring-provider",
                "subprocess",
                "--compile-bytecode",
            ],
            [
                "--default-index",
                "https://index.example/simple",
                "--index=https://extra.example/simple",
                "--allow-insecure-host",
                "extra.example",
                "--index-strategy",
                "unsafe-best-match",
                "--keyring-provider",
                "subprocess",
            ],
            id="uv-spellings",
        ),
    ],
)
def test_extract_index_options(pip_args: list[str], expected: list[str]) -> None:
    assert extract_index_options(pip_args) == expected


@pytest.mark.parametrize(
    ("pip_args", "expected"),
    [
        pytest.param(
            ["--no-cache-dir", "--proxy", "http://proxy.example:3128", "--cert", "/ca.pem", "--pre"],
            ["--proxy", "http://proxy.example:3128", "--cert", "/ca.pem"],
            id="separate-value",
        ),
        pytest.param(
            ["--client-cert=/client.pem", "--timeout=30", "--default-timeout", "40", "--retries=2", "--prox=http://p"],
            ["--client-cert=/client.pem", "--timeout=30", "--default-timeout", "40", "--retries=2", "--proxy=http://p"],
            id="attached-value-and-prefix",
        ),
        pytest.param(
            ["--index-url", "https://index.example/simple", "--trusted-host", "index.example", "--no-index", "-U"],
            ["--index-url", "https://index.example/simple", "--trusted-host", "index.example", "--no-index"],
            id="index-options",
        ),
        pytest.param(["--no-cache-dir", "--pre"], [], id="none"),
        pytest.param(["--isolated", "--no-proxy-env", "--pre"], ["--isolated", "--no-proxy-env"], id="flags"),
    ],
)
def test_extract_index_connection_options(pip_args: list[str], expected: list[str]) -> None:
    assert extract_index_connection_options(pip_args) == expected


def test_extract_index_connection_options_keeps_uv_directory() -> None:
    assert extract_index_connection_options(["--no-cache-dir", "--directory=project"]) == ["--directory=project"]


@pytest.mark.parametrize(
    "arguments",
    [
        pytest.param(["--directory", "project"], id="directory"),
        pytest.param(["--project", "project"], id="project"),
        pytest.param(["--config-file", "uv.toml"], id="config-file"),
        pytest.param(["--no-config"], id="no-config"),
    ],
)
def test_uv_index_configuration_is_recorded_and_cannot_translate_to_pip(arguments: list[str]) -> None:
    assert extract_index_options(["--no-cache", *arguments], backend="uv") == arguments
    with pytest.raises(PipxError) as failure:
        translate_pip_args(arguments, PIP, "demo")
    assert f"{' '.join(arguments)} has no pip equivalent" in failure.value.raw_message


@pytest.mark.parametrize("option", ["--proxy", "--cert", "--client-cert", "--timeout", "--retries", "--index-url"])
def test_extract_index_connection_options_missing_value(option: str) -> None:
    with pytest.raises(PipxError, match=re.escape(f"Missing value for {option!r} in --pip-args.")):
        extract_index_connection_options(["--no-cache-dir", option])


@pytest.mark.parametrize(
    ("pip_args", "expected"),
    [
        pytest.param(["--editable"], True, id="long"),
        pytest.param(["-e"], True, id="short"),
        pytest.param(["--no-cache-dir", "-qe"], True, id="grouped-short"),
        pytest.param(["--edit"], True, id="abbreviated-long"),
        pytest.param(["-e", "./other"], False, id="editable-spec-of-its-own"),
        pytest.param(["--editable=./other"], False, id="editable-spec-with-equals"),
        pytest.param(["--no-editable"], False, id="no-editable"),
        pytest.param(["--no-editable", "-e"], False, id="uv-disable-editable"),
        pytest.param(["--no-editable-package=other-project demo_project", "-e"], False, id="uv-disable-this-package"),
        pytest.param(["--no-editable-package=other-project", "-e"], True, id="uv-disable-another-package"),
        pytest.param(["--", "-e"], False, id="positional"),
        pytest.param(["--proxy", "-e"], False, id="another-options-value"),
        pytest.param([], False, id="none"),
    ],
)
def test_installs_editable(pip_args: list[str], expected: bool) -> None:
    assert installs_editable(pip_args, "demo-project") is expected


def test_preserve_editable_install_keeps_option_values_and_other_requirements() -> None:
    assert preserve_editable_install(["--proxy", "--", "--", "./other"], ["-e"]) == [
        "--proxy",
        "--",
        "./other",
        "--editable",
    ]


def test_preserve_editable_install_honors_explicit_disable() -> None:
    assert preserve_editable_install(["--no-editable"], ["-e"], "demo-project") == ["--no-editable"]


def test_extract_index_options_leaves_connection_options() -> None:
    assert extract_index_options(["--proxy", "http://proxy.example:3128", "-i", "https://index.example"]) == [
        "-i",
        "https://index.example",
    ]


@pytest.mark.parametrize(
    "option",
    [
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
        "--trusted-host",
    ],
)
def test_extract_index_options_missing_value(option: str) -> None:
    with pytest.raises(PipxError, match=re.escape(f"Missing value for {option!r} in --pip-args.")):
        extract_index_options(["--no-cache-dir", option])


@pytest.mark.parametrize(
    ("package_spec", "expected"),
    [
        pytest.param("Black[d]==22.8.0", "black==22.8.0", id="requirement"),
        pytest.param(
            "black[d] @ https://files.example/black.whl", "black @ https://files.example/black.whl", id="pep508"
        ),
        pytest.param("https://files.example/black.whl", "https://files.example/black.whl", id="url"),
    ],
)
def test_source_without_extras(package_spec: str, expected: str) -> None:
    assert source_without_extras(package_spec) == expected


def test_source_without_extras_local_path(tmp_path: Path) -> None:
    assert source_without_extras(f"{tmp_path}[d]") == str(tmp_path.resolve())


@pytest.mark.parametrize(
    ("package_or_url", "expected"),
    [
        pytest.param("black[jupyter]==22.8.0", "black[d,jupyter]==22.8.0", id="requirement"),
        pytest.param("https://files.example/black.whl", "black[d] @ https://files.example/black.whl", id="url"),
        pytest.param("black[D]==22.8.0", "black[D]==22.8.0", id="extra-spelling"),
    ],
)
def test_add_extras(package_or_url: str, expected: str) -> None:
    assert add_extras(package_or_url, "black", {"d"}) == expected


def test_add_extras_local_path(tmp_path: Path) -> None:
    assert add_extras(f"{tmp_path}[jupyter]", "black", {"d"}) == f"{tmp_path.resolve()}[d,jupyter]"


@pytest.mark.parametrize(
    ("pip_args", "index_args", "expected"),
    [
        pytest.param(
            ["--project", "/workspace", "--allow-insecure-host=old", "--keyring-provider=disabled", "--", "operand"],
            ["--trusted-host", "new", "--trusted-host=another"],
            [
                "--project",
                "/workspace",
                "--keyring-provider=disabled",
                "--trusted-host",
                "new",
                "--trusted-host=another",
                "--",
                "operand",
            ],
            id="replace-connection-option-by-alias",
        ),
        pytest.param(
            ["--index-url=old", "--keyring-provider", "disabled"],
            ["--project=/workspace", "--keyring-provider=subprocess"],
            ["--project=/workspace", "--keyring-provider=subprocess"],
            id="project-selects-sources",
        ),
        pytest.param(
            ["--no-cache-dir", "--index-url", "https://old.example/simple", "--pre"],
            ["--find-links", "/wheels"],
            ["--no-cache-dir", "--pre", "--find-links", "/wheels"],
            id="pip-spellings",
        ),
        pytest.param(
            [
                "--default-index",
                "https://old.example/simple",
                "--index=https://extra.example/simple",
                "--compile-bytecode",
            ],
            ["--default-index", "https://new.example/simple"],
            ["--compile-bytecode", "--default-index", "https://new.example/simple"],
            id="uv-spellings",
        ),
    ],
)
def test_replace_index_options(pip_args: list[str], index_args: list[str], expected: list[str]) -> None:
    assert replace_index_options(pip_args, index_args) == expected


def test_connection_option_rejects_an_incomplete_recorded_source() -> None:
    with pytest.raises(PipxError, match="Missing value for '--find-links' in --pip-args"):
        replace_index_options(["--index-url=old", "--find-links"], ["--keyring-provider=disabled"])


def test_replacing_recorded_index_keeps_a_delimiter_value_and_positional_tail() -> None:
    pip_args: Final[list[str]] = ["--config-settings", "--", "--index-url", "old", "--", "side-package"]

    assert replace_index_options(pip_args, ["--index-url", "new"]) == [
        "--config-settings",
        "--",
        "--index-url",
        "new",
        "--",
        "side-package",
    ]


def test_adding_editable_flag_keeps_dash_prefixed_operand_a_path() -> None:
    pip_args: Final[list[str]] = ["--pre", "--", "-project/subdir"]

    updated: Final[list[str]] = with_editable_pip_args(pip_args)

    assert updated == ["--pre", f".{os.sep}{Path('-project/subdir')}", "--editable"]


@pytest.mark.parametrize(
    ("package_spec_in", "package_name_out"),
    [
        pytest.param("Black", "black", id="name"),
        pytest.param("https://github.com/ambv/black/archive/18.9b0.zip", None, id="url"),
        pytest.param("black @ https://github.com/ambv/black/archive/18.9b0.zip", None, id="pep508-url"),
        pytest.param("black-18.9b0-py36-none-any.whl", None, id="whl"),
        pytest.param("black-18.9b0.tar.gz", None, id="tar-gz"),
        pytest.param("black-18.9b0.zip", None, id="zip"),
        pytest.param("black-18.9b0.tar", None, id="tar"),
        pytest.param("black-18.9b0.tgz", None, id="tgz"),
        pytest.param("black-18.9b0.tar.bz2", None, id="tar-bz2"),
        pytest.param("black-18.9b0.tbz", None, id="tbz"),
        pytest.param("black-18.9b0.tar.xz", None, id="tar-xz"),
        pytest.param("black-18.9b0.txz", None, id="txz"),
        pytest.param("black-18.9b0.tlz", None, id="tlz"),
        pytest.param("black-18.9b0.tar.lz", None, id="tar-lz"),
        pytest.param("black-18.9b0.tar.lzma", None, id="tar-lzma"),
        pytest.param("black-18.9b0.TAR.GZ", None, id="uppercase-tar-gz"),
    ],
)
def test_valid_pypi_name(package_spec_in: str, package_name_out: str | None) -> None:
    assert valid_pypi_name(package_spec_in) == package_name_out


@pytest.mark.parametrize(
    "name", [pytest.param("pkg-1.0.tar.xz", id="lowercase"), pytest.param("Pkg-1.0.TAR.XZ", id="uppercase")]
)
def test_parse_specifier_for_install_bare_archive(name: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    (archive := tmp_path / name).touch()
    monkeypatch.chdir(tmp_path)
    assert parse_specifier_for_install(name, []) == (str(archive.resolve()), [])


def test_parse_specifier_for_install_missing_bare_archive(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.chdir(tmp_path)
    with pytest.raises(PipxError, match=r"pkg-1\.0\.tar\.xz does not exist"):
        parse_specifier_for_install("pkg-1.0.tar.xz", [])


@pytest.mark.parametrize(
    "parse",
    [
        pytest.param(lambda package_spec: parse_specifier_for_install(package_spec, [])[0], id="install"),
        pytest.param(parse_specifier_for_metadata, id="metadata"),
        pytest.param(parse_specifier_for_upgrade, id="upgrade"),
    ],
)
@pytest.mark.parametrize(
    "package_spec",
    [
        pytest.param("./missing-project", id="relative"),
        pytest.param("./missing-project[extra]", id="extras"),
        pytest.param("path/doesnt/exist", id="nested"),
    ],
)
def test_parse_specifier_reports_missing_local_path(
    parse: Callable[[str], str], package_spec: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.chdir(tmp_path)
    expected: Final[str] = package_spec.removesuffix("[extra]")
    with pytest.raises(PipxError, match=rf"^{re.escape(expected)} does not exist$"):
        parse(package_spec)


@pytest.mark.skipif(os.name != "nt", reason="drive-relative paths are specific to Windows")
def test_missing_drive_relative_path(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.chdir(tmp_path)
    missing: Final[str] = f"{tmp_path.drive}missing-project"
    with pytest.raises(PipxError, match=rf"^{re.escape(missing)} does not exist$"):
        parse_specifier_for_install(missing, [])


def test_parse_specifier_for_install_unparsable_name_without_separator(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.chdir(tmp_path)
    with pytest.raises(PipxError, match=r"^Unable to parse package spec: missing project$"):
        parse_specifier_for_install("missing project", [])


@pytest.mark.parametrize(
    ("package_spec", "installed_spec", "expected"),
    [
        pytest.param("black>=22,<23", "black==22.8.0", True, id="within-range"),
        pytest.param("black<22", "black==22.8.0", False, id="outside-range"),
        pytest.param("Black", "black==22.8.0", True, id="name-case"),
        pytest.param("black[colorama]", "black==22.8.0", False, id="extra-missing"),
        pytest.param("black[colorama]", "black[colorama]==22.8.0", True, id="extra-installed"),
        pytest.param("black[Jupyter_Extra]", "black[jupyter-extra]==22.8.0", True, id="extra-spelling"),
        pytest.param("black @ https://example.com/black.whl", "black==22.8.0", False, id="pep508-url"),
        pytest.param("https://example.com/black.whl", "black==22.8.0", False, id="url"),
    ],
)
def test_package_spec_satisfied(package_spec: str, installed_spec: str, expected: bool) -> None:
    assert package_spec_satisfied(package_spec, "black", "22.8.0", installed_spec) is expected


@pytest.mark.parametrize(
    ("package_spec_in", "package_name", "package_spec_out"),
    [
        pytest.param(
            "https://github.com/ambv/black/archive/18.9b0.zip",
            "black",
            "https://github.com/ambv/black/archive/18.9b0.zip",
            id="url",
        ),
        pytest.param(
            "nox@https://github.com/ambv/black/archive/18.9b0.zip",
            "black",
            "black @ https://github.com/ambv/black/archive/18.9b0.zip",
            id="pep508-url-renamed",
        ),
        pytest.param(
            "nox[extra]@https://github.com/ambv/black/archive/18.9b0.zip",
            "black",
            "black[extra] @ https://github.com/ambv/black/archive/18.9b0.zip",
            id="pep508-url-extra-renamed",
        ),
        pytest.param("black-18.9b0.tar.xz", "black", "black-18.9b0.tar.xz", id="archive"),
        pytest.param("Black-18.9b0.TAR.XZ", "black", "Black-18.9b0.TAR.XZ", id="uppercase-archive"),
    ],
)
def test_fix_package_name(package_spec_in: str, package_name: str, package_spec_out: str) -> None:
    assert fix_package_name(package_spec_in, package_name) == package_spec_out


@pytest.fixture
def bare_archive(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    (archive := tmp_path / "repeatme-0.1-py3-none-any.whl").touch()
    monkeypatch.chdir(tmp_path)
    return archive


@pytest.mark.parametrize(
    "extras",
    [
        pytest.param("", id="none"),
        pytest.param("[cow]", id="single"),
        pytest.param("[tools,cow]", id="unsorted"),
        pytest.param(" [tools, cow]", id="spaced"),
    ],
)
def test_parse_specifier_bare_archive_matches_explicit_path(bare_archive: Path, extras: str) -> None:
    assert parse_specifier_for_metadata(f"{bare_archive.name}{extras}") == parse_specifier_for_metadata(
        f"./{bare_archive.name}{extras.lstrip()}"
    )


def test_local_path_extras_keep_the_project_directory(tmp_path: Path) -> None:
    (project := tmp_path / "project").mkdir()
    (tmp_path / "project[docs]").mkdir()
    spec: Final[str] = f"{project}[docs]"

    assert (source_without_extras(spec), get_extras(spec)) == (str(project), {"docs"})


@pytest.mark.parametrize(
    "source",
    [
        pytest.param("../my%20project", id="path"),
        pytest.param("file:../my%20project", id="file-url"),
    ],
)
def test_named_local_reference_keeps_the_callers_directory(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, source: str
) -> None:
    (caller := tmp_path / "caller").mkdir()
    monkeypatch.chdir(caller)
    spec: Final[str] = f"demo[docs] @ {source}#subdirectory=app"
    expected: Final[str] = f"demo[docs] @ {(tmp_path / 'my project').as_uri()}#subdirectory=app"

    assert (parse_specifier_for_install(spec, []), resolve_local_path(spec)) == ((expected, []), expected)


@SKIP_IF_WINDOWS
def test_named_local_reference_preserves_filename_bytes(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.chdir(tmp_path)
    assert resolve_local_path("demo @ ./source%FF") == f"demo @ {tmp_path.as_uri()}/source%FF"


def test_trailing_separator_keeps_a_literal_directory_name(tmp_path: Path) -> None:
    (project := tmp_path / "project[docs]").mkdir()
    spec: Final[str] = f"{project}{os.sep}"

    assert (parse_specifier_for_metadata(spec), get_extras(spec)) == (spec, set())


@pytest.mark.skipif(os.name != "nt", reason="drive-relative paths are specific to Windows")
def test_named_local_reference_on_current_drive(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.chdir(tmp_path)
    assert resolve_local_path(f"demo @ {tmp_path.drive}project") == f"demo @ {(tmp_path / 'project').as_uri()}"


@pytest.mark.parametrize(
    ("reference", "message"),
    [
        pytest.param("#subdirectory=app", "must name a file or directory", id="empty-path"),
        pytest.param("https://[host/project", "Unable to parse package spec", id="malformed-authority"),
    ],
)
def test_named_local_reference_requires_a_valid_source(reference: str, message: str) -> None:
    with pytest.raises(PipxError, match=message):
        parse_specifier_for_install(f"project @ {reference}", [])


def test_parse_specifier_bare_archive_extras_before_trailing_space(bare_archive: Path) -> None:
    assert parse_specifier_for_metadata(f"{bare_archive.name}[cow] ") == f"{bare_archive}[cow]"


def test_get_extras_bare_archive(bare_archive: Path) -> None:
    assert get_extras(f"{bare_archive.name}[tools,cow]") == {"cow", "tools"}


@pytest.mark.parametrize(
    "suffix",
    [
        pytest.param("==0.1", id="specifier"),
        pytest.param("; python_version > '3'", id="marker"),
        pytest.param(" @ https://example.com/repeatme-0.1-py3-none-any.whl", id="url"),
    ],
)
def test_parse_specifier_bare_archive_rejects_non_extras(bare_archive: Path, suffix: str) -> None:
    with pytest.raises(PipxError, match=r"^Only extras can follow the local archive"):
        parse_specifier_for_metadata(f"{bare_archive.name}[cow]{suffix}")


@pytest.mark.parametrize(
    ("package_spec", "expected"),
    [
        pytest.param("pipx", "pipx", id="name"),
        pytest.param("PiPx_stylized.name", "pipx-stylized-name", id="normalized-name"),
        pytest.param("pipx==0.15.0", "pipx==0.15.0", id="pinned"),
        pytest.param("pipx>=0.15.0", "pipx>=0.15.0", id="lower-bound"),
        pytest.param("pipx<=0.15.0", "pipx<=0.15.0", id="upper-bound"),
        pytest.param('pipx;python_version>="3.6"', "pipx", id="marker"),
        pytest.param('pipx==0.15.0;python_version>="3.6"', "pipx==0.15.0", id="pinned-marker"),
        pytest.param("pipx[extra1]", "pipx[extra1]", id="extra"),
        pytest.param("pipx[extra1, extra2]", "pipx[extra1,extra2]", id="extras"),
        pytest.param("src/pipx", str((_ROOT / "src" / "pipx").resolve()), id="local-path"),
        pytest.param(
            "git+https://github.com/cs01/nox.git@5ea70723e9e6",
            "git+https://github.com/cs01/nox.git@5ea70723e9e6",
            id="vcs-url",
        ),
        pytest.param(
            "nox@git+https://github.com/cs01/nox.git@5ea70723e9e6",
            "nox @ git+https://github.com/cs01/nox.git@5ea70723e9e6",
            id="pep508-vcs-url",
        ),
        pytest.param(
            "https://github.com/ambv/black/archive/18.9b0.zip",
            "https://github.com/ambv/black/archive/18.9b0.zip",
            id="url",
        ),
        pytest.param(
            "black@https://github.com/ambv/black/archive/18.9b0.zip",
            "black @ https://github.com/ambv/black/archive/18.9b0.zip",
            id="pep508-url",
        ),
        pytest.param(
            "black @ https://github.com/ambv/black/archive/18.9b0.zip",
            "black @ https://github.com/ambv/black/archive/18.9b0.zip",
            id="pep508-url-spaced",
        ),
        pytest.param(
            "black[extra] @ https://github.com/ambv/black/archive/18.9b0.zip",
            "black[extra] @ https://github.com/ambv/black/archive/18.9b0.zip",
            id="pep508-url-extra",
        ),
        pytest.param(
            'my-project[cli] @ git+ssh://git@bitbucket.org/my-company/myproject.git ; python_version<"3.8"',
            "my-project[cli] @ git+ssh://git@bitbucket.org/my-company/myproject.git",
            id="pep508-ssh-url-marker",
        ),
    ],
)
def test_parse_specifier_for_metadata(
    package_spec: str, expected: str, monkeypatch: pytest.MonkeyPatch, root: Path
) -> None:
    monkeypatch.chdir(root)

    assert parse_specifier_for_metadata(package_spec) == expected


@pytest.mark.parametrize(
    ("package_spec", "expected"),
    [
        pytest.param("pipx", "pipx", id="name"),
        pytest.param("PiPx_stylized.name", "pipx-stylized-name", id="normalized-name"),
        pytest.param("pipx==0.15.0", "pipx", id="pinned"),
        pytest.param("pipx>=0.15.0", "pipx", id="lower-bound"),
        pytest.param("pipx<=0.15.0", "pipx", id="upper-bound"),
        pytest.param('pipx;python_version>="3.6"', "pipx", id="marker"),
        pytest.param('pipx==0.15.0;python_version>="3.6"', "pipx", id="pinned-marker"),
        pytest.param("pipx[extra1]", "pipx[extra1]", id="extra"),
        pytest.param("pipx[extra1, extra2]", "pipx[extra1,extra2]", id="extras"),
        pytest.param("src/pipx", str((_ROOT / "src" / "pipx").resolve()), id="local-path"),
        pytest.param(
            "git+https://github.com/cs01/nox.git@5ea70723e9e6",
            "git+https://github.com/cs01/nox.git@5ea70723e9e6",
            id="vcs-url",
        ),
        pytest.param(
            "nox@git+https://github.com/cs01/nox.git@5ea70723e9e6",
            "nox @ git+https://github.com/cs01/nox.git@5ea70723e9e6",
            id="pep508-vcs-url",
        ),
        pytest.param(
            "https://github.com/ambv/black/archive/18.9b0.zip",
            "https://github.com/ambv/black/archive/18.9b0.zip",
            id="url",
        ),
        pytest.param(
            "black@https://github.com/ambv/black/archive/18.9b0.zip",
            "black @ https://github.com/ambv/black/archive/18.9b0.zip",
            id="pep508-url",
        ),
        pytest.param(
            "black @ https://github.com/ambv/black/archive/18.9b0.zip",
            "black @ https://github.com/ambv/black/archive/18.9b0.zip",
            id="pep508-url-spaced",
        ),
        pytest.param(
            "black[extra] @ https://github.com/ambv/black/archive/18.9b0.zip",
            "black[extra] @ https://github.com/ambv/black/archive/18.9b0.zip",
            id="pep508-url-extra",
        ),
        pytest.param(
            'my-project[cli] @ git+ssh://git@bitbucket.org/my-company/myproject.git ; python_version<"3.8"',
            "my-project[cli] @ git+ssh://git@bitbucket.org/my-company/myproject.git",
            id="pep508-ssh-url-marker",
        ),
    ],
)
def test_parse_specifier_for_upgrade(
    package_spec: str, expected: str, monkeypatch: pytest.MonkeyPatch, root: Path
) -> None:
    monkeypatch.chdir(root)

    assert parse_specifier_for_upgrade(package_spec) == expected


@pytest.mark.parametrize(
    "parse",
    [
        pytest.param(parse_specifier_for_metadata, id="metadata"),
        pytest.param(parse_specifier_for_upgrade, id="upgrade"),
    ],
)
@pytest.mark.parametrize(
    "package_spec",
    [
        pytest.param("https:/github.com/ambv/black/archive/18.9b0.zip", id="url-single-slash"),
        pytest.param("https://[::1/package.whl", id="unclosed-ipv6-host"),
        pytest.param("https://[invalid]/package.whl", id="invalid-ipv6-host"),
    ],
)
def test_parse_specifier_rejects_unparsable_spec(
    parse: Callable[[str], str], package_spec: str, monkeypatch: pytest.MonkeyPatch, root: Path
) -> None:
    monkeypatch.chdir(root)

    with pytest.raises(PipxError, match=r"^Unable to parse package spec"):
        parse(package_spec)


@pytest.mark.parametrize(
    "parse",
    [
        pytest.param(parse_specifier_for_metadata, id="metadata"),
        pytest.param(parse_specifier_for_upgrade, id="upgrade"),
    ],
)
@pytest.mark.parametrize("package_spec", [pytest.param("", id="empty"), pytest.param("   ", id="blank")])
def test_parse_specifier_rejects_blank_spec_in_project_directory(
    parse: Callable[[str], str], package_spec: str, monkeypatch: pytest.MonkeyPatch, root: Path
) -> None:
    monkeypatch.chdir(root)

    with pytest.raises(PipxError, match=rf"^Unable to parse package spec: {re.escape(repr(package_spec))}$"):
        parse(package_spec)


@pytest.mark.parametrize(
    ("package_spec", "expected"),
    [
        pytest.param(
            "https://alice:secret@[::1/package.whl",
            "https://****:****@[::1/package.whl",
            id="unclosed-ipv6-host",
        ),
        pytest.param(
            "https://alice:secret@example\uff0f.com/package.whl",
            "https://****:****@example\uff0f.com/package.whl",
            id="invalid-netloc-normalization",
        ),
    ],
)
def test_parse_specifier_for_install_rejects_malformed_url(package_spec: str, expected: str) -> None:
    with pytest.raises(PipxError) as exc:
        parse_specifier_for_install(package_spec, [])

    assert str(exc.value) == f"Unable to parse package spec: {expected}"


@pytest.mark.parametrize(
    "option", [pytest.param("--find-links", id="find-links"), pytest.param("--report", id="report")]
)
def test_parse_specifier_for_install_rejects_malformed_pip_arg_url(option: str) -> None:
    with pytest.raises(PipxError) as exc:
        parse_specifier_for_install("black", [option, "https://alice:secret@[::1/simple"])

    assert str(exc.value) == "Unable to parse pip argument: https://****:****@[::1/simple"


@pytest.mark.parametrize(
    ("package_spec", "pip_args", "expected", "warning"),
    [
        pytest.param(
            "pipx==0.15.0", ["--editable"], ("pipx==0.15.0", []), "Ignoring --editable", id="editable-requirement"
        ),
        pytest.param(
            'pipx==0.15.0;python_version>="3.6"',
            [],
            ("pipx==0.15.0", []),
            'Ignoring environment markers (python_version >= "3.6") in package',
            id="marker",
        ),
        pytest.param(
            "pipx==0.15.0",
            ["--no-cache-dir", "--editable"],
            ("pipx==0.15.0", ["--no-cache-dir"]),
            "Ignoring --editable",
            id="editable-among-other-args",
        ),
        pytest.param(
            "git+https://github.com/cs01/nox.git@5ea70723e9e6",
            ["--editable"],
            ("git+https://github.com/cs01/nox.git@5ea70723e9e6", []),
            "Ignoring --editable",
            id="editable-vcs-url",
        ),
        pytest.param(
            "https://github.com/ambv/black/archive/18.9b0.zip",
            ["--editable"],
            ("https://github.com/ambv/black/archive/18.9b0.zip", []),
            "Ignoring --editable",
            id="editable-url",
        ),
    ],
)
def test_parse_specifier_for_install_warns(
    package_spec: str,
    pip_args: list[str],
    expected: tuple[str, list[str]],
    warning: str,
    caplog: pytest.LogCaptureFixture,
) -> None:
    assert (parse_specifier_for_install(package_spec, pip_args), warning in caplog.text) == (expected, True)


@pytest.mark.parametrize(
    ("pip_args", "expected"),
    [
        pytest.param(["--editable", "--pre"], [], id="long-separated"),
        pytest.param(["--edit", "--"], [], id="abbreviated-with-dash-value"),
        pytest.param(["--edit"], [], id="abbreviated-without-value"),
        pytest.param(["--no-cache-dir", "--editable", "--pre", "--pre"], ["--no-cache-dir", "--pre"], id="middle"),
    ],
)
def test_parse_specifier_for_install_drops_editable_with_value(
    pip_args: list[str], expected: list[str], caplog: pytest.LogCaptureFixture
) -> None:
    assert (parse_specifier_for_install("pycowsay", pip_args), "Ignoring --editable" in caplog.text) == (
        ("pycowsay", expected),
        True,
    )


def test_parse_specifier_for_install_keeps_editable_value_of_other_option(caplog: pytest.LogCaptureFixture) -> None:
    assert (
        parse_specifier_for_install("pycowsay", ["--config-settings", "--editable"]),
        "Ignoring --editable" in caplog.text,
    ) == (("pycowsay", ["--config-settings", "--editable"]), False)


def test_parse_specifier_for_install_keeps_raw_editable_file_url(tmp_path: Path) -> None:
    source: Final[str] = (tmp_path / "project").as_uri()

    assert parse_specifier_for_install(source, ["-e"]) == (source, ["-e"])


@pytest.mark.parametrize(
    ("given", "expected"),
    [
        pytest.param(["--editable=./side"], ["--editable=./side"], id="attached"),
        pytest.param(["--edit", "./side"], ["--editable", "./side"], id="abbreviated"),
        pytest.param(["--edit", "-side/subdir"], ["--editable", "-side/subdir"], id="abbreviated-dash-path"),
        pytest.param(["--edit", "--side/subdir"], ["--editable", "--side/subdir"], id="abbreviated-two-dash-path"),
        pytest.param(["--edit", "--side/"], ["--editable", "--side/"], id="abbreviated-path-with-trailing-slash"),
    ],
)
def test_parse_specifier_for_install_keeps_explicit_editable_source(given: list[str], expected: list[str]) -> None:
    assert parse_specifier_for_install("pycowsay", given) == ("pycowsay", expected)
    assert parse_specifier_for_install("pycowsay", expected) == ("pycowsay", expected)


@pytest.mark.parametrize("value", [pytest.param("--side", id="path"), pytest.param("--side[extra]", id="extras")])
def test_parse_specifier_for_install_keeps_an_existing_editable_dash_path(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, value: str
) -> None:
    (tmp_path / "--side").mkdir()
    monkeypatch.chdir(tmp_path)

    assert parse_specifier_for_install("pycowsay", ["--edit", value]) == ("pycowsay", ["--editable", value])


@pytest.mark.parametrize(
    ("package_path", "extras", "pip_args"),
    [
        pytest.param("src/pipx", "", ["--editable"], id="editable-path"),
        pytest.param(f"{_TEST_DATA_PATH}/local_extras", "", [], id="path"),
        pytest.param(f"{_TEST_DATA_PATH}/local_extras", "[cow]", [], id="path-extras"),
        pytest.param(f"{_TEST_DATA_PATH}/local_extras", "", ["--editable"], id="editable-dot-path"),
        pytest.param(f"{_TEST_DATA_PATH}/local_extras", "[cow]", ["--editable"], id="editable-path-extras"),
    ],
)
def test_parse_specifier_for_install_local_path(
    package_path: str, extras: str, pip_args: list[str], monkeypatch: pytest.MonkeyPatch, root: Path
) -> None:
    monkeypatch.chdir(root)

    assert parse_specifier_for_install(f"{package_path}{extras}", pip_args) == (
        f"{(root / package_path).resolve()}{extras}",
        pip_args,
    )


@pytest.mark.parametrize(
    ("pip_args_in", "pip_args_expected"),
    [
        pytest.param(
            ["-c", "https://example.com/constraints.txt"],
            ["-c", "https://example.com/constraints.txt"],
            id="short-separated-url",
        ),
        pytest.param(
            ["-chttps://example.com/constraints.txt"],
            ["-chttps://example.com/constraints.txt"],
            id="short-attached-url",
        ),
        pytest.param(
            ["--constraint", "https://example.com/constraints.txt"],
            ["--constraint", "https://example.com/constraints.txt"],
            id="long-separated-url",
        ),
        pytest.param(
            ["--constraint=https://example.com/constraints.txt"],
            ["--constraint=https://example.com/constraints.txt"],
            id="long-equals-url",
        ),
        pytest.param(
            ["-c", "constraints.txt"], ["-c", str(Path("constraints.txt").resolve())], id="short-separated-path"
        ),
        pytest.param(["-cconstraints.txt"], [f"-c{Path('constraints.txt').resolve()}"], id="short-attached-path"),
        pytest.param(
            ["--constraint=constraints.txt"],
            [f"--constraint={Path('constraints.txt').resolve()}"],
            id="long-equals-path",
        ),
    ],
)
def test_parse_specifier_for_install_constraint_args(pip_args_in: list[str], pip_args_expected: list[str]) -> None:
    assert parse_specifier_for_install("pipx", pip_args_in) == ("pipx", pip_args_expected)


@pytest.mark.parametrize(
    "package_spec",
    [
        pytest.param("git+file:///tmp/project@main", id="git"),
        pytest.param("hg+file:///tmp/project@default", id="mercurial"),
        pytest.param("file:///opt/wheels/demo-1-py3-none-any.whl", id="file"),
        pytest.param("file:///opt/wheels%20with%20spaces/demo-1.tar.gz#sha256=abc", id="file-quoted-space"),
        pytest.param("file:///C:/wheels/demo-1-py3-none-any.whl", id="file-windows-drive"),
    ],
)
def test_parse_specifier_for_install_accepts_local_url(package_spec: str) -> None:
    assert parse_specifier_for_install(package_spec, []) == (package_spec, [])


@pytest.mark.parametrize(
    "package_spec",
    [
        pytest.param("file:relative.whl", id="file"),
        pytest.param("git+file:relative", id="git"),
        pytest.param("https:/example.com/demo.whl", id="https-single-slash"),
    ],
)
def test_parse_specifier_for_install_rejects_hostless_relative_url(package_spec: str) -> None:
    with pytest.raises(PipxError, match="Unable to parse package spec"):
        parse_specifier_for_install(package_spec, [])


@pytest.mark.parametrize(
    ("pip_args_in", "pip_args_expected"),
    [
        pytest.param(
            ["-f", "https://example.com/wheels"], ["-f", "https://example.com/wheels"], id="short-separated-url"
        ),
        pytest.param(["-fhttps://example.com/wheels"], ["-fhttps://example.com/wheels"], id="short-attached-url"),
        pytest.param(
            ["--find-links", "https://example.com/wheels"],
            ["--find-links", "https://example.com/wheels"],
            id="long-separated-url",
        ),
        pytest.param(
            ["--find-links=https://example.com/wheels"],
            ["--find-links=https://example.com/wheels"],
            id="long-equals-url",
        ),
        pytest.param(["-f", "wheels"], ["-f", str(Path("wheels").resolve())], id="short-separated-path"),
        pytest.param(["-fwheels"], [f"-f{Path('wheels').resolve()}"], id="short-attached-path"),
        pytest.param(["--find-links=wheels"], [f"--find-links={Path('wheels').resolve()}"], id="long-equals-path"),
    ],
)
def test_parse_specifier_for_install_find_links_args(pip_args_in: list[str], pip_args_expected: list[str]) -> None:
    assert parse_specifier_for_install("pipx", pip_args_in) == ("pipx", pip_args_expected)


@pytest.mark.parametrize(
    "option",
    [
        "--build-constraint",
        "-r",
        "--requirement",
        "--requirements-from-script",
        "-t",
        "--target",
        "--root",
        "--prefix",
        "--src",
        "--source",
        "--source-dir",
        "--source-directory",
        "--report",
        "--log",
        "--log-file",
        "--local-log",
        "--cert",
        "--client-cert",
        "--cache-dir",
    ],
)
def test_parse_specifier_for_install_path_option_separated(option: str) -> None:
    assert parse_specifier_for_install("pipx", [option, "file"]) == ("pipx", [option, str(Path("file").resolve())])


@pytest.mark.parametrize("option", ["--requirement", "--cert", "--cache-dir"])
def test_parse_specifier_for_install_path_option_equals(option: str) -> None:
    assert parse_specifier_for_install("pipx", [f"{option}=file"]) == ("pipx", [f"{option}={Path('file').resolve()}"])


@pytest.mark.parametrize("option", ["-r", "-t"])
def test_parse_specifier_for_install_path_option_attached(option: str) -> None:
    assert parse_specifier_for_install("pipx", [f"{option}file"]) == ("pipx", [f"{option}{Path('file').resolve()}"])


@pytest.mark.parametrize(
    "kept",
    [
        pytest.param(["--report", "-"], id="report-stdout"),
        pytest.param(["--report=-"], id="report-stdout-equals"),
        pytest.param(["-r", "https://example.com/requirements.txt"], id="requirement-url"),
        pytest.param(["-rhttps://example.com/requirements.txt"], id="requirement-url-attached"),
    ],
)
def test_parse_specifier_for_install_path_option_keeps_value(kept: list[str]) -> None:
    assert parse_specifier_for_install("pipx", [*kept, "--log", "file"]) == (
        "pipx",
        [*kept, "--log", str(Path("file").resolve())],
    )


@pytest.mark.parametrize(
    ("pyproject", "expected"),
    [
        pytest.param(b'[project]\nname = "Foo_Bar.X"\n', "Foo_Bar.X", id="static"),
        pytest.param(b'[project]\nname = "demo"\ndynamic = ["version"]\n', "demo", id="other-field-dynamic"),
        pytest.param(b"", None, id="no-project-table"),
        pytest.param(b'[project]\nversion = "1"\n', None, id="no-name"),
        pytest.param(b"[project]\nname = 1\n", None, id="name-not-string"),
        pytest.param(b'[project]\nname = "-bad-"\n', None, id="name-invalid"),
        pytest.param(b'[project]\nname = "demo"\ndynamic = ["name"]\n', None, id="name-dynamic"),
        pytest.param(b'[project]\nname = "demo"\ndynamic = "name"\n', None, id="dynamic-not-list"),
        pytest.param(b"[project\n", None, id="invalid-toml"),
        pytest.param(b'[project]\nname = "\xff"\n', None, id="not-utf8"),
    ],
)
def test_static_project_name(tmp_path: Path, pyproject: bytes, expected: str | None) -> None:
    (tmp_path / "pyproject.toml").write_bytes(
        b'[build-system]\nrequires = ["hatchling"]\nbuild-backend = "hatchling.build"\n' + pyproject
    )

    assert static_project_name(f"{tmp_path}[extra]") == expected


def test_static_project_name_without_pyproject(tmp_path: Path) -> None:
    assert static_project_name(f"{tmp_path}[extra]") is None


@pytest.mark.parametrize(
    ("build_system", "expected"),
    [
        pytest.param('requires = ["hatchling"]\nbuild-backend = "hatchling.build"', "demo", id="hatchling"),
        pytest.param('requires = ["flit_core>=3.2,<4"]\nbuild-backend = "flit_core.buildapi"', "demo", id="flit-core"),
        pytest.param('requires = ["pdm-backend"]\nbuild-backend = "pdm.backend"', "demo", id="pdm-backend"),
        pytest.param('requires = ["uv_build>=0.8"]\nbuild-backend = "uv_build"', "demo", id="uv-build"),
        pytest.param('requires = ["setuptools"]\nbuild-backend = "setuptools.build_meta"', "demo", id="setuptools"),
        pytest.param(
            'requires = ["setuptools>=40,<70"]\nbuild-backend = "setuptools.build_meta"',
            "demo",
            id="setuptools-61-allowed",
        ),
        pytest.param(
            'requires = ["poetry-core==2.1.*"]\nbuild-backend = "poetry.core.masonry.api"', "demo", id="poetry-core-2"
        ),
        pytest.param(
            'requires = ["poetry-core>=2.1"]\nbuild-backend = "poetry.core.masonry.api"',
            "demo",
            id="poetry-core-above-2",
        ),
        pytest.param(
            'requires = ["poetry-core>=1,<2"]\nbuild-backend = "poetry.core.masonry.api"', None, id="poetry-core-1"
        ),
        pytest.param(
            'requires = ["setuptools<61"]\nbuild-backend = "setuptools.build_meta"', None, id="setuptools-before-61"
        ),
        pytest.param(
            'requires = ["flit_core==3.1.*"]\nbuild-backend = "flit_core.buildapi"', None, id="flit-core-before-3.2"
        ),
        pytest.param(
            'requires = ["setuptools===custom"]\nbuild-backend = "setuptools.build_meta"', None, id="arbitrary-equality"
        ),
        pytest.param('requires = ["wheel"]\nbuild-backend = "setuptools.build_meta"', None, id="backend-not-required"),
        pytest.param('build-backend = "setuptools.build_meta"', None, id="no-requires"),
        pytest.param(
            'requires = ["setuptools"]\nbuild-backend = "setuptools.build_meta:__legacy__"', None, id="legacy"
        ),
        pytest.param('requires = ["maturin"]\nbuild-backend = "maturin"', None, id="unknown-backend"),
        pytest.param('requires = ["hatchling"]\nbuild-backend = ["hatchling.build"]', None, id="backend-not-string"),
        pytest.param(
            'requires = []\nbuild-backend = "hatchling.build"\nbackend-path = ["."]', None, id="in-tree-backend"
        ),
        pytest.param('requires = ["setuptools"]', None, id="no-backend"),
    ],
)
def test_static_project_name_build_backend(tmp_path: Path, build_system: str, expected: str | None) -> None:
    (tmp_path / "pyproject.toml").write_text(
        f'[build-system]\n{build_system}\n[project]\nname = "demo"\n', encoding="utf-8"
    )

    assert static_project_name(str(tmp_path)) == expected


def test_static_project_name_unreadable_pyproject(tmp_path: Path) -> None:
    (tmp_path / "pyproject.toml").mkdir()

    assert static_project_name(str(tmp_path)) is None


@pytest.mark.parametrize(
    ("entries", "expected"),
    [
        pytest.param({"foo_bar_x-1.dist-info/METADATA": "Name: Foo_Bar.X\n"}, "Foo_Bar.X", id="declared"),
        pytest.param({"foo_bar_x/__init__.py": ""}, None, id="no-dist-info"),
        pytest.param({"nested/foo_bar_x-1.dist-info/METADATA": "Name: Foo_Bar.X\n"}, None, id="nested-dist-info"),
        pytest.param(
            {"foo-1.dist-info/METADATA": "Name: foo\n", "bar-1.dist-info/METADATA": "Name: bar\n"},
            None,
            id="multiple-dist-info",
        ),
        pytest.param({"foo_bar_x-1.dist-info/METADATA": "Version: 1\n"}, None, id="no-name"),
        pytest.param({"foo_bar_x-1.dist-info/METADATA": "Name: -bad-\n"}, None, id="name-invalid"),
        pytest.param({"foo_bar_x-1.dist-info/METADATA": "Name: f\u00e9\n"}, None, id="name-not-ascii"),
    ],
)
def test_wheel_project_name(
    make_wheel: Callable[[dict[str, str]], Path], entries: dict[str, str], expected: str | None
) -> None:
    assert wheel_project_name(f"{make_wheel(entries)}[extra]") == expected


def test_wheel_project_name_rejects_other_distribution(make_wheel: Callable[[dict[str, str]], Path]) -> None:
    wheel: Final[Path] = make_wheel({"notes-1.dist-info/METADATA": "Name: notes\n"})
    with pytest.raises(PipxError, match=r"wheel filename specifies 'foo-bar-x'"):
        wheel_project_name(str(wheel))


@pytest.mark.parametrize(
    "spec",
    [
        pytest.param("sample @ https://example.org/Sample%5FTool-1-py3-none-any.whl?download=1", id="named-url"),
        pytest.param("https://example.org/Sample_Tool-1-py3-none-any.whl#sha256=abcd", id="url-fragment"),
        pytest.param("file:///wheels/Sample_Tool-1-py3-none-any.whl", id="file-url"),
        pytest.param('https://example.org/Sample_Tool-1-py3-none-any.whl; python_version >= "3"', id="url-marker"),
        pytest.param("https://example.org/Sample_Tool-1-py3-none-any.whl/", id="trailing-slash"),
        pytest.param("https://example.org/files%2FSample_Tool-1-py3-none-any.whl%2F", id="encoded-separators"),
    ],
)
def test_wheel_source_name_checks_the_requested_filename(spec: str) -> None:
    with pytest.raises(PipxError, match=r"wheel filename specifies 'sample-tool'"):
        validate_wheel_source_name(spec, "notes")


def test_wheel_source_name_reports_invalid_wheel_filename() -> None:
    with pytest.raises(PipxError, match="Invalid wheel filename"):
        validate_wheel_source_name("https://example.org/archive.whl", "sample")


def test_wheel_project_name_not_a_zip(tmp_path: Path) -> None:
    (wheel := tmp_path / "foo-1-py3-none-any.whl").write_bytes(b"not a zip")

    assert wheel_project_name(str(wheel)) is None


def test_wheel_project_name_missing(tmp_path: Path) -> None:
    assert wheel_project_name(str(tmp_path / "foo-1-py3-none-any.whl")) is None


def test_wheel_project_name_ignores_other_archives(
    make_wheel: Callable[[dict[str, str]], Path], tmp_path: Path
) -> None:
    archive: Final[Path] = make_wheel({"foo_bar_x-1.dist-info/METADATA": "Name: Foo_Bar.X\n"}).rename(
        tmp_path / "foo_bar_x-1.zip"
    )

    assert wheel_project_name(str(archive)) is None
