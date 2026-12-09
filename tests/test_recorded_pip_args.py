from __future__ import annotations

import os
import re
import shutil
import sys
from typing import TYPE_CHECKING, Final

import pytest

from harness import SKIP_IF_WINDOWS, run_pipx_cli, write_wheel
from pipx.backends import PIP, UV
from pipx.package_specifier import (
    absolute_path_pip_args,
    changeable_by_others,
    extract_index_options,
    kept_recorded_pip_args,
    recordable_pip_args,
    replayable_pip_args,
    translate_pip_args,
    trusted_recorded_pip_args,
    with_recorded_index,
)
from pipx.paths import CTX
from pipx.pipx_metadata_file import PipxMetadata
from pipx.util import PipxError

if TYPE_CHECKING:
    from pathlib import Path

    from pytest_mock import MockerFixture

_ONE_SHOT_OPTIONS: Final[list[str]] = [
    "-r",
    "--requirement",
    "--requirements",
    "--requirements-from-script",
    "--group",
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
    "--cache-dir",
]


@pytest.fixture
def shared_dir(tmp_path: Path) -> Path:
    shared: Final[Path] = tmp_path.resolve() / "shared"
    shared.mkdir()
    shared.chmod(0o777)
    return shared


@pytest.fixture
def sticky_dir(tmp_path: Path) -> Path:
    sticky: Final[Path] = tmp_path.resolve() / "sticky"
    sticky.mkdir()
    sticky.chmod(0o1777)
    return sticky


@pytest.mark.parametrize("option", _ONE_SHOT_OPTIONS)
def test_recordable_pip_args_drops_one_shot_option_separated(option: str) -> None:
    assert recordable_pip_args(["--pre", option, "value", "--no-compile"]) == ["--pre", "--no-compile"]


@pytest.mark.parametrize("option", _ONE_SHOT_OPTIONS)
def test_recordable_pip_args_drops_one_shot_option_equals(option: str) -> None:
    assert recordable_pip_args([f"{option}=value", "--no-compile"]) == ["--no-compile"]


@pytest.mark.parametrize("option", ["-r", "-t"])
def test_recordable_pip_args_drops_one_shot_option_attached(option: str) -> None:
    assert recordable_pip_args([f"{option}value", "--no-compile"]) == ["--no-compile"]


def test_recordable_pip_args_drops_trailing_one_shot_option() -> None:
    assert recordable_pip_args(["--no-compile", "--log"]) == ["--no-compile"]


@pytest.mark.parametrize(
    ("pip_args", "expected"),
    [
        pytest.param(["-qr", "/shared/req.txt"], ["-q"], id="clustered-separated"),
        pytest.param(["-qr/shared/req.txt"], ["-q"], id="clustered-attached"),
        pytest.param(["-qr=/shared/req.txt"], ["-q"], id="clustered-equals"),
        pytest.param(["-vvUr", "/shared/req.txt"], ["-vvU"], id="clustered-flags"),
        pytest.param(["-qt/shared/target"], ["-q"], id="clustered-target"),
        pytest.param(["--log-f", "/shared/pip.log"], [], id="abbreviated-log-file"),
        pytest.param(["--loc=/shared/pip.log"], [], id="abbreviated-local-log"),
        pytest.param(["--rep", "/shared/report.json"], [], id="abbreviated-report"),
        pytest.param(["--cache-d", "/shared/cache"], [], id="abbreviated-cache-dir"),
        pytest.param(["--requirem", "/shared/req.txt"], [], id="ambiguous-requirement"),
        pytest.param(["--requiremen=/shared/req.txt"], [], id="ambiguous-requirement-equals"),
        pytest.param(["--ro", "/shared/root"], [], id="ambiguous-root"),
        pytest.param(["--user"], [], id="user-install"),
    ],
)
def test_recordable_pip_args_drops_one_shot_spelling(pip_args: list[str], expected: list[str]) -> None:
    assert recordable_pip_args([*pip_args, "--no-compile"]) == [*expected, "--no-compile"]


@pytest.mark.parametrize(
    "kept",
    [
        pytest.param(["-c", "constraints.txt"], id="constraint"),
        pytest.param(["--build-constraint=constraints.txt"], id="build-constraint"),
        pytest.param(["-fwheels"], id="find-links-attached"),
        pytest.param(["--find-links", "wheels"], id="find-links"),
        pytest.param(["--cert", "ca.pem"], id="cert"),
        pytest.param(["--client-cert=client.pem"], id="client-cert"),
        pytest.param(["--index-url", "https://index.example/simple"], id="index-url"),
        pytest.param(["--index", "https://index.example/simple"], id="uv-index"),
        pytest.param(["--extra", "dev"], id="uv-extra"),
        pytest.param(["-vv", "--pre"], id="flag-cluster"),
        pytest.param(["--no-b", ":all:"], id="ambiguous-prefix"),
        pytest.param(["--requir", "requirements.txt"], id="ambiguous-prefix-of-a-flag"),
        pytest.param(["--no-deps=yes"], id="flag-with-value"),
        pytest.param(["-x"], id="unknown-short"),
    ],
)
def test_recordable_pip_args_keeps_replayable_option(kept: list[str]) -> None:
    assert recordable_pip_args(kept) == kept


@pytest.mark.parametrize(
    ("pip_args", "expected"),
    [
        pytest.param(["-qf", "/wheels"], ["-q", "-f", "/wheels"], id="clustered-find-links"),
        pytest.param(["-qc/c.txt"], ["-q", "-c/c.txt"], id="clustered-constraint"),
        pytest.param(["-f=/wheels"], ["-f", "/wheels"], id="short-equals"),
        pytest.param(["--find-l", "/wheels"], ["--find-links", "/wheels"], id="abbreviated-find-links"),
        pytest.param(["--find-l=/wheels"], ["--find-links=/wheels"], id="abbreviated-equals"),
        pytest.param(["--constr", "/c.txt"], ["--constraint", "/c.txt"], id="abbreviated-constraint"),
        pytest.param(["--cer", "/ca.pem"], ["--cert", "/ca.pem"], id="abbreviated-cert"),
        pytest.param(["--no-ind"], ["--no-index"], id="abbreviated-flag"),
    ],
)
def test_recordable_pip_args_spells_out_option(pip_args: list[str], expected: list[str]) -> None:
    assert recordable_pip_args(pip_args) == expected


@pytest.mark.parametrize(
    ("pip_args", "expected"),
    [
        pytest.param(["-qf", "wheels"], ["-q", "-f", "{base}{sep}wheels"], id="clustered"),
        pytest.param(["--find-l=wheels"], ["--find-links={base}{sep}wheels"], id="abbreviated"),
        pytest.param(["-vc", "c.txt"], ["-v", "-c", "{base}{sep}c.txt"], id="clustered-constraint"),
        pytest.param(["--project", "proj"], ["--project", "{base}{sep}proj"], id="uv-project"),
        pytest.param(["--directory=work"], ["--directory={base}{sep}work"], id="uv-directory"),
    ],
)
def test_absolute_path_pip_args_resolves_spelling(tmp_path: Path, pip_args: list[str], expected: list[str]) -> None:
    base: Final[Path] = tmp_path.resolve()

    assert absolute_path_pip_args(pip_args, base) == [token.format(base=base, sep=os.sep) for token in expected]


@pytest.mark.parametrize(
    ("pip_args", "expected"),
    [
        pytest.param(["--index", "./simple"], ["--index", "{uri}/simple"], id="relative-path"),
        pytest.param(["--index=repo=index/simple"], ["--index=repo={uri}/index/simple"], id="named-path"),
        pytest.param(["--index=repo=simple"], ["--index=repo={uri}/simple"], id="named-single-component"),
        pytest.param(
            ["--index", "repo=./main configured ./extra"],
            ["--index", "repo={uri}/main configured {uri}/extra"],
            id="multiple-locations",
        ),
        pytest.param(
            ["--index=repo=https://example.org/simple"], ["--index=repo=https://example.org/simple"], id="url"
        ),
        pytest.param(["--default-index", "configured"], ["--default-index", "configured"], id="configured-name"),
        pytest.param(["--index-url", "./simple"], ["--index-url", "{uri}/simple"], id="pip-default-index"),
        pytest.param(["--extra-index-url=./extra"], ["--extra-index-url={uri}/extra"], id="pip-extra-index"),
        pytest.param(
            ["--default-index=./simple", "--directory", "work"],
            ["--default-index={uri}/simple", "--directory", "{base}{sep}work"],
            id="explicit-directory",
        ),
    ],
)
def test_absolute_path_pip_args_keeps_uv_index_locations(
    tmp_path: Path, pip_args: list[str], expected: list[str]
) -> None:
    base: Final[Path] = tmp_path.resolve() / "project folder"

    assert absolute_path_pip_args(pip_args, base) == [
        token.format(base=base, sep=os.sep, uri=base.as_uri()) for token in expected
    ]


@pytest.mark.skipif(shutil.which("uv") is None, reason="uv binary not on PATH")
@pytest.mark.usefixtures("pipx_temp_env")
def test_install_from_a_relative_uv_index(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    wheel: Final[Path] = write_wheel(tmp_path / "simple" / "mytool", "mytool", "1.0")
    wheel.with_name("index.html").write_text(f'<a href="{wheel.name}">{wheel.name}</a>', encoding="utf-8")
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("UV_OFFLINE", "1")

    assert not run_pipx_cli(["install", "--backend", "uv", "mytool", "--pip-args=--default-index=./simple"])

    metadata = PipxMetadata(CTX.venvs / "mytool").main_package
    assert (metadata.package_version, metadata.pip_args) == (
        "1.0",
        [f"--default-index={wheel.parent.parent.resolve().as_uri()}"],
    )


@pytest.mark.parametrize(
    ("pip_args", "expected"),
    [
        pytest.param(["-qf", "/wheels", "--pre"], ["-f", "/wheels"], id="clustered-find-links"),
        pytest.param(["--find-l", "/wheels"], ["--find-links", "/wheels"], id="abbreviated-find-links"),
        pytest.param(["--index-u", "https://i.example"], ["--index-url", "https://i.example"], id="abbreviated-index"),
        pytest.param(
            ["--b", "--index-url", "https://i.example"], ["--index-url", "https://i.example"], id="after-flag"
        ),
    ],
)
def test_extract_index_options_reads_spelling(pip_args: list[str], expected: list[str]) -> None:
    assert extract_index_options(pip_args) == expected


@pytest.mark.parametrize(
    ("pip_args", "expected"),
    [
        pytest.param(["-r", "requirements.txt", "--no-compile"], ["--no-compile"], id="separated"),
        pytest.param(["-qr", "requirements.txt"], ["-q"], id="clustered"),
        pytest.param(["--requirem", "requirements.txt", "--no-compile"], ["--no-compile"], id="ambiguous-prefix"),
        pytest.param(["--user", "--no-compile"], ["--no-compile"], id="user-install"),
    ],
)
def test_replayable_pip_args_drops_one_shot_option(tmp_path: Path, pip_args: list[str], expected: list[str]) -> None:
    assert replayable_pip_args(pip_args, tmp_path) == expected


@pytest.mark.parametrize("option", ["--cert", "--config-file", "--overrides", "--excludes", "--project", "--directory"])
def test_replayable_pip_args_resolves_relative_path_against_venv(tmp_path: Path, option: str) -> None:
    assert replayable_pip_args([option, "file"], tmp_path) == [option, str((tmp_path / "file").resolve())]


@pytest.mark.parametrize(
    "pip_args",
    [
        pytest.param(["--find-links="], id="find-links-equals"),
        pytest.param(["--find-links", ""], id="find-links-separate"),
        pytest.param(["-f", ""], id="find-links-short"),
        pytest.param(["--project="], id="uv-project"),
        pytest.param(["--requirement", "  "], id="requirement-blank"),
    ],
)
def test_absolute_path_pip_args_rejects_empty_path(tmp_path: Path, pip_args: list[str]) -> None:
    with pytest.raises(PipxError, match=r"is empty\. Pass a path or leave the option out\."):
        absolute_path_pip_args(pip_args, tmp_path)


def test_trusted_recorded_pip_args_rejects_empty_path(tmp_path: Path) -> None:
    with pytest.raises(PipxError, match=r"--find-links is empty\."):
        trusted_recorded_pip_args(["--find-links="], tmp_path)


def test_absolute_path_pip_args_keeps_group_name(tmp_path: Path) -> None:
    assert absolute_path_pip_args(["--group", "dev"], tmp_path) == ["--group", "dev"]


@SKIP_IF_WINDOWS
def test_recorded_uv_directory_checks_config_ancestors(tmp_path: Path) -> None:
    (parent := tmp_path / "shared").mkdir()
    parent.chmod(0o1777)
    (directory := parent / "project").mkdir(mode=0o700)

    with pytest.raises(PipxError, match=rf"another account can change {re.escape(str(parent))}"):
        trusted_recorded_pip_args(["--directory", str(directory)], tmp_path)


@SKIP_IF_WINDOWS
@pytest.mark.parametrize("config_name", ["uv.toml", "pyproject.toml"])
def test_recorded_uv_directory_checks_configuration_file(
    tmp_path: Path, mocker: MockerFixture, config_name: str
) -> None:
    (directory := tmp_path / "project").mkdir()
    config = tmp_path / config_name
    config.touch()
    config.chmod(0o660)
    mocker.patch(
        "pipx.package_specifier.changeable_by_others",
        autospec=True,
        side_effect=lambda path, **kwargs: None if path == directory else changeable_by_others(path, **kwargs),
    )

    with pytest.raises(PipxError, match=rf"another account can change {re.escape(str(config))}"):
        trusted_recorded_pip_args(["--directory", str(directory)], tmp_path)


@SKIP_IF_WINDOWS
def test_replayable_pip_args_keeps_path_others_can_change(shared_dir: Path) -> None:
    pip_args: Final[list[str]] = ["--find-links", str(shared_dir / "wheels")]

    assert replayable_pip_args(pip_args, shared_dir) == pip_args


@pytest.mark.parametrize(
    "kept",
    [
        pytest.param(["--find-links", "https://wheels.example/"], id="url"),
        pytest.param(["--find-links"], id="missing-value"),
    ],
)
def test_replayable_pip_args_keeps_value_without_local_path(tmp_path: Path, kept: list[str]) -> None:
    assert replayable_pip_args(kept, tmp_path) == kept


@SKIP_IF_WINDOWS
@pytest.mark.parametrize(
    ("pip_args", "spelled"),
    [
        pytest.param(["--find-links", "{shared}/wheels"], "--find-links {shared}/wheels", id="separated"),
        pytest.param(["--find-links={shared}/wheels"], "--find-links={shared}/wheels", id="equals"),
        pytest.param(["-f{shared}/wheels"], "-f{shared}/wheels", id="attached"),
        pytest.param(["-qf", "{shared}/wheels"], "-f {shared}/wheels", id="clustered"),
        pytest.param(["--find-l", "{shared}/wheels"], "--find-links {shared}/wheels", id="abbreviated"),
        pytest.param(["--constr", "{shared}/c.txt"], "--constraint {shared}/c.txt", id="abbreviated-constraint"),
        pytest.param(["--cert", "{shared}/ca.pem"], "--cert {shared}/ca.pem", id="cert"),
        pytest.param(["--con", "{shared}/c.txt"], "--con {shared}/c.txt", id="ambiguous-constraint"),
        pytest.param(["--b", "-f", "{shared}/wheels"], "-f {shared}/wheels", id="after-ambiguous-flag"),
        pytest.param(["-b", "{shared}/c.txt"], "-b {shared}/c.txt", id="uv-build-constraints"),
        pytest.param(["-f", "{venv}/wheels,{shared}/wheels"], "-f {venv}/wheels,{shared}/wheels", id="uv-comma"),
        pytest.param(["--config-file", "{shared}/uv.toml"], "--config-file {shared}/uv.toml", id="uv-config-file"),
        pytest.param(["--config-file={shared}/uv.toml"], "--config-file={shared}/uv.toml", id="uv-config-file-equals"),
        pytest.param(["--overrides", "{shared}/o.txt"], "--overrides {shared}/o.txt", id="uv-overrides"),
        pytest.param(["--override", "{shared}/o.txt"], "--override {shared}/o.txt", id="uv-override"),
        pytest.param(["--excludes", "{shared}/x.txt"], "--excludes {shared}/x.txt", id="uv-excludes"),
        pytest.param(["--exclude", "{shared}/x.txt"], "--exclude {shared}/x.txt", id="uv-exclude"),
        pytest.param(["--project", "{shared}"], "--project {shared}", id="uv-project"),
        pytest.param(["--directory={shared}/work"], "--directory={shared}/work", id="uv-directory"),
    ],
)
def test_trusted_recorded_pip_args_refuses_source_others_can_change(
    shared_dir: Path, tmp_path: Path, pip_args: list[str], spelled: str
) -> None:
    venv: Final[Path] = tmp_path.resolve() / "venv"
    expected: Final[str] = (
        f"venv: refusing to replay the recorded {spelled}: another account can change {{shared}}, and with it what "
        "gets installed. Move the file or directory to a place only you and root can change, or pass the options "
        "again with --pip-args to use them for this run."
    )

    with pytest.raises(PipxError) as error:
        trusted_recorded_pip_args([argument.format(shared=shared_dir, venv=venv) for argument in pip_args], venv)

    assert str(error.value) == expected.format(shared=shared_dir, venv=venv)


@SKIP_IF_WINDOWS
@pytest.mark.parametrize(
    "pip_args",
    [
        pytest.param(["-f", "{shared_uri}/wheels"], id="find-links-file-url"),
        pytest.param(["--index-url", "{shared_uri}/simple"], id="index-url-file-url"),
        pytest.param(["-i{shared}/simple"], id="index-url-path"),
        pytest.param(["--extra-index-url={shared_uri}/simple"], id="extra-index-url"),
        pytest.param(["--index", "internal={shared_uri}/simple"], id="uv-named-index"),
        pytest.param(["--default-index", "{shared}/simple"], id="uv-default-index"),
        pytest.param(["-i", "simple"], id="relative-index-in-venv"),
    ],
)
def test_trusted_recorded_pip_args_refuses_local_index_others_can_change(shared_dir: Path, pip_args: list[str]) -> None:
    with pytest.raises(PipxError, match=re.escape(f"another account can change {shared_dir},")):
        trusted_recorded_pip_args(
            [argument.format(shared=shared_dir, shared_uri=shared_dir.as_uri()) for argument in pip_args], shared_dir
        )


@SKIP_IF_WINDOWS
@pytest.mark.parametrize(
    "args",
    [
        pytest.param(["--find-links", "{uri}"], id="wheelhouse"),
        pytest.param(["--index-url", "{uri}"], id="index"),
        pytest.param(["-e", "{alias}"], id="editable"),
        pytest.param(["project @ {uri}"], id="direct-reference"),
        pytest.param(["--", "{alias}"], id="operand"),
    ],
)
def test_replayed_sources_require_protected_link_targets(tmp_path: Path, args: list[str]) -> None:
    source: Final[Path] = tmp_path / "project"
    source.mkdir()
    source.chmod(0o770)
    alias: Final[Path] = tmp_path / "alias"
    alias.symlink_to(source, target_is_directory=True)
    with pytest.raises(PipxError, match=re.escape(str(source))):
        trusted_recorded_pip_args([arg.format(uri=alias.as_uri(), alias=alias) for arg in args], tmp_path)


@SKIP_IF_WINDOWS
def test_link_entry_ownership_can_be_checked_without_reading_the_target(tmp_path: Path) -> None:
    target: Final[Path] = tmp_path / "completion"
    target.touch()
    target.chmod(0o660)
    alias: Final[Path] = tmp_path / "published"
    alias.symlink_to(target)
    assert (changeable_by_others(alias), changeable_by_others(alias, follow_leaf_symlink=False)) == (target, None)


@SKIP_IF_WINDOWS
@pytest.mark.parametrize(
    "pip_args",
    [
        pytest.param(["-c", "{sticky}/constraints.txt"], id="missing-path"),
        pytest.param(["--find-links", "{sticky}"], id="the-directory-itself"),
    ],
)
def test_trusted_recorded_pip_args_refuses_sticky_dir(sticky_dir: Path, tmp_path: Path, pip_args: list[str]) -> None:
    with pytest.raises(PipxError, match=re.escape(f"another account can change {sticky_dir},")):
        trusted_recorded_pip_args([argument.format(sticky=sticky_dir) for argument in pip_args], tmp_path)


@SKIP_IF_WINDOWS
@pytest.mark.parametrize("mode", [pytest.param(0o770, id="group-only"), pytest.param(0o775, id="public-read")])
def test_trusted_recorded_pip_args_refuses_group_writable_directory(tmp_path: Path, mode: int) -> None:
    wheels: Final[Path] = tmp_path.resolve() / "wheels"
    wheels.mkdir()
    wheels.chmod(mode)

    with pytest.raises(PipxError, match=re.escape(f"another account can change {wheels},")):
        trusted_recorded_pip_args(["--find-links", str(wheels)], tmp_path)


@SKIP_IF_WINDOWS
def test_trusted_recorded_pip_args_refuses_group_writable_parent(tmp_path: Path) -> None:
    directory: Final[Path] = tmp_path.resolve() / "group"
    directory.mkdir()
    directory.chmod(0o775)
    constraints: Final[Path] = directory / "constraints.txt"
    constraints.touch()

    with pytest.raises(PipxError, match=re.escape(f"another account can change {directory},")):
        trusted_recorded_pip_args(["--constraint", str(constraints)], tmp_path)


@SKIP_IF_WINDOWS
@pytest.mark.skipif(sys.platform != "win32" and os.geteuid() == 0, reason="root owns the files it creates")
def test_trusted_recorded_pip_args_refuses_path_owned_by_another_account(tmp_path: Path, mocker: MockerFixture) -> None:
    certificate: Final[Path] = tmp_path.resolve() / "ca.pem"
    certificate.write_text("", encoding="utf-8")
    mocker.patch("os.geteuid", return_value=certificate.stat().st_uid + 1, autospec=True)

    with pytest.raises(PipxError, match=re.escape(f"another account can change {certificate},")):
        trusted_recorded_pip_args(["--cert", str(certificate)], tmp_path)


@SKIP_IF_WINDOWS
def test_trusted_recorded_pip_args_keeps_own_path_in_sticky_dir(sticky_dir: Path, tmp_path: Path) -> None:
    wheels: Final[Path] = sticky_dir / "wheels"
    wheels.mkdir(mode=0o755)

    assert trusted_recorded_pip_args(["--find-links", str(wheels)], tmp_path) == ["--find-links", str(wheels)]


@pytest.mark.parametrize(
    "pip_args",
    [
        pytest.param(["--find-links", "https://wheels.example/"], id="url"),
        pytest.param(["--index-url", "https://index.example/simple"], id="index-url"),
        pytest.param(["--find-links"], id="missing-value"),
        pytest.param(["--log", "{shared}/pip.log"], id="not-a-source"),
    ],
)
def test_trusted_recorded_pip_args_keeps_value_without_shared_source(shared_dir: Path, pip_args: list[str]) -> None:
    recorded: Final[list[str]] = [argument.format(shared=shared_dir) for argument in pip_args]

    assert trusted_recorded_pip_args(recorded, shared_dir.parent) == recorded


@pytest.mark.parametrize(
    ("pip_args", "recorded", "expected"),
    [
        pytest.param([], ["-i", "https://i.example", "--pre"], ["-i", "https://i.example", "--pre"], id="no-pip-args"),
        pytest.param(["--no-cache-dir"], ["-i", "https://i.example", "--pre"], ["-i", "https://i.example"], id="other"),
        pytest.param(["-c", "c.txt"], ["--no-index", "-f", "/wheels"], ["--no-index", "-f", "/wheels"], id="offline"),
        pytest.param(
            ["--find-links", "/new"],
            ["--index-url", "https://i.example", "-f", "/old"],
            ["--index-url", "https://i.example"],
            id="find-links",
        ),
        pytest.param(
            ["--trusted-host", "i.example"],
            ["--index-url=https://i.example", "--extra-index-url", "https://e.example"],
            ["--index-url=https://i.example", "--extra-index-url", "https://e.example"],
            id="trusted-host",
        ),
        pytest.param(
            ["--index", "https://n.example"],
            ["--default-index", "https://i.example", "--extra-index-url", "https://e.example"],
            ["--default-index", "https://i.example"],
            id="extra-index",
        ),
        pytest.param(
            ["--index-strategy", "first-index"],
            ["--index", "https://i.example", "--index-strategy", "unsafe-best-match"],
            ["--index", "https://i.example"],
            id="uv-index-strategy",
        ),
        pytest.param(["--index-url", "https://n.example"], ["-i", "https://i.example", "-f", "/w"], [], id="index"),
        pytest.param(["-i", "https://n.example"], ["--default-index", "https://i.example"], [], id="short-index"),
        pytest.param(["--default-index=https://n.example"], ["--index-url", "https://i.example"], [], id="uv-index"),
        pytest.param(["--pypi-url", "https://n.example"], ["--index-url", "https://i.example"], [], id="pypi-url"),
        pytest.param(["--no-index", "-f", "/wheels"], ["--extra-index-url", "https://e.example"], [], id="no-index"),
        pytest.param(["--no-cache-dir"], ["--directory", "/project"], ["--directory", "/project"], id="uv-directory"),
        pytest.param(["--directory=/new"], ["--directory", "/project"], [], id="replace-uv-directory"),
    ],
)
def test_kept_recorded_pip_args(pip_args: list[str], recorded: list[str], expected: list[str]) -> None:
    assert kept_recorded_pip_args(pip_args, recorded, UV, UV) == expected


@pytest.mark.parametrize(
    ("pip_args", "recorded", "recorded_backend", "command_backend", "expected"),
    [
        pytest.param(
            ["--extra-index-url", "https://extra.example/simple"],
            ["--index", "https://private.example/simple"],
            PIP,
            PIP,
            ["--index-url", "https://private.example/simple"],
            id="pip-recorded-default",
        ),
        pytest.param(
            ["--extra-index-url", "https://extra.example/simple"],
            ["--index", "https://private.example/simple"],
            PIP,
            UV,
            ["--index-url", "https://private.example/simple"],
            id="pip-recorded-uv-command",
        ),
        pytest.param(
            ["--index", "https://new.example/simple"],
            ["--index-url", "https://private.example/simple"],
            PIP,
            PIP,
            [],
            id="pip-command-default",
        ),
        pytest.param(
            ["--no-cache-dir"],
            ["--extra", "https://private.example/simple"],
            PIP,
            PIP,
            ["--extra-index-url", "https://private.example/simple"],
            id="pip-recorded-extra",
        ),
        pytest.param(
            ["--extra-index-url", "https://new.example/simple"],
            ["--index", "https://private.example/simple"],
            UV,
            PIP,
            [],
            id="uv-recorded-extra",
        ),
    ],
)
def test_kept_recorded_pip_args_backend(
    pip_args: list[str], recorded: list[str], recorded_backend: str, command_backend: str, expected: list[str]
) -> None:
    assert kept_recorded_pip_args(pip_args, recorded, recorded_backend, command_backend) == expected


def test_with_recorded_index_keeps_index_in_front(tmp_path: Path) -> None:
    recorded: Final[list[str]] = ["--index-url", "https://index.example/simple", "--pre"]

    assert with_recorded_index(["--no-cache-dir"], recorded, tmp_path, UV) == [
        "--index-url",
        "https://index.example/simple",
        "--no-cache-dir",
    ]


@SKIP_IF_WINDOWS
def test_with_recorded_index_refuses_kept_index_others_can_change(shared_dir: Path) -> None:
    recorded: Final[list[str]] = ["--index-url", f"{shared_dir.as_uri()}/simple"]

    with pytest.raises(PipxError, match="refusing to replay the recorded --index-url"):
        with_recorded_index(["--no-cache-dir"], recorded, shared_dir.parent, UV)


@SKIP_IF_WINDOWS
def test_with_recorded_index_accepts_replaced_index_others_can_change(shared_dir: Path) -> None:
    recorded: Final[list[str]] = ["--index-url", f"{shared_dir.as_uri()}/simple"]
    pip_args: Final[list[str]] = ["--index-url", "https://index.example/simple"]

    assert with_recorded_index(pip_args, recorded, shared_dir.parent, UV) == pip_args


@pytest.mark.parametrize(
    ("pip_args", "backend", "expected"),
    [
        pytest.param(
            ["--allow-insecure-host=", "--default-index", "https://i.example"],
            PIP,
            ["--index-url", "https://i.example"],
            id="empty-insecure-host-to-pip",
        ),
        pytest.param(
            ["--allow-insecure-host=", "--no-index", "--find-links", "/wheels"],
            PIP,
            ["--no-index", "--find-links", "/wheels"],
            id="empty-insecure-host-offline-to-pip",
        ),
        pytest.param(
            ["--allow-insecure-host=", "--default-index=/local/path"],
            PIP,
            ["--index-url", "/local/path"],
            id="empty-insecure-host-local-index-to-pip",
        ),
        pytest.param(
            ["--trusted-host=", "--index-url", "https://i.example"],
            UV,
            ["--default-index", "https://i.example"],
            id="empty-trusted-host-to-uv",
        ),
        pytest.param(
            ["--allow-insecure-host", "localhost", "--default-index", "https://i.example"],
            PIP,
            ["--trusted-host", "localhost", "--index-url", "https://i.example"],
            id="separate-value",
        ),
        pytest.param(["-i", "https://i.example"], UV, ["--default-index", "https://i.example"], id="short-separate"),
    ],
)
def test_translate_pip_args_keeps_index_after_empty_value(
    pip_args: list[str], backend: str, expected: list[str]
) -> None:
    assert translate_pip_args(pip_args, backend, "tool") == (expected, [])
