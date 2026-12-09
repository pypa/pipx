from __future__ import annotations

import json
import shutil
from typing import TYPE_CHECKING, Final

import pytest

import pipx.main
from harness import (
    SKIP_IF_WINDOWS,
    app_name,
    drop_extra_app,
    file_or_symlink,
    local_git_spec,
    run_pipx_cli,
    write_wheel,
)
from pipx.commands import common
from pipx.paths import CTX
from pipx.pipx_metadata_file import PIPX_INFO_FILENAME, PipxMetadata
from pipx.venv import Venv

if TYPE_CHECKING:
    from collections.abc import Callable
    from pathlib import Path

    from pytest_mock import MockerFixture, MockType

    from pipx.pipx_metadata_file import PackageInfo


@pytest.mark.parametrize(
    ("scope_args", "pip_command"),
    [
        pytest.param([], "list", id="list"),
        pytest.param([], "list --format=freeze", id="splits-single-argument"),
        pytest.param(["--global"], "list", id="global", marks=SKIP_IF_WINDOWS),
    ],
)
@pytest.mark.usefixtures("pipx_temp_env")
def test_runpip(scope_args: list[str], pip_command: str) -> None:
    assert not run_pipx_cli(["install", *scope_args, "pycowsay"])
    assert not run_pipx_cli(["runpip", *scope_args, "pycowsay", pip_command])


@pytest.mark.parametrize(
    ("pip_command", "expected"),
    [
        pytest.param("list --format 'freeze'", "pycowsay==", id="quoted-value"),
        pytest.param("list --format freeze --exclude O'Brien", "pycowsay==", id="apostrophe-in-word"),
    ],
)
@pytest.mark.usefixtures("pipx_temp_env")
def test_runpip_splits_windows_command_line(
    mocker: MockerFixture, capfd: pytest.CaptureFixture[str], pip_command: str, expected: str
) -> None:
    assert not run_pipx_cli(["install", "pycowsay"])
    capfd.readouterr()
    mocker.patch.object(pipx.main, "WINDOWS", True)

    assert not run_pipx_cli(["runpip", "pycowsay", pip_command])

    assert expected in capfd.readouterr().out


@pytest.mark.usefixtures("pipx_temp_env")
def test_runpip_unwraps_windows_quoted_command_line(mocker: MockerFixture) -> None:
    assert not run_pipx_cli(["install", "pycowsay"])
    mocker.patch.object(pipx.main, "WINDOWS", True)
    run_pip: Final[MockType] = mocker.patch("pipx.commands.run_pip.run_pip", return_value=0, autospec=True)

    assert not run_pipx_cli(["runpip", "pycowsay", "'a b'"])

    assert run_pip.call_args.args[2] == ["a", "b"]


@SKIP_IF_WINDOWS
@pytest.mark.usefixtures("pipx_temp_env")
def test_runpip_keeps_posix_quoted_word(mocker: MockerFixture) -> None:
    assert not run_pipx_cli(["install", "pycowsay"])
    run_pip: Final[MockType] = mocker.patch("pipx.commands.run_pip.run_pip", return_value=0, autospec=True)

    assert not run_pipx_cli(["runpip", "pycowsay", "'a b'"])

    assert run_pip.call_args.args[2] == ["a b"]


@pytest.mark.usefixtures("pipx_temp_env")
def test_runpip_rejects_unclosed_quote(capfd: pytest.CaptureFixture[str]) -> None:
    assert not run_pipx_cli(["install", "pycowsay"])
    capfd.readouterr()

    assert run_pipx_cli(["runpip", "pycowsay", "list --format 'freeze"]) == 1

    assert "invalid pip arguments: No closing quotation" in capfd.readouterr().err


@pytest.mark.parametrize(
    "pip_args",
    [
        pytest.param(["list"], id="list"),
        pytest.param(["install", "--upgrade", "pycowsay"], id="same-exposed-apps"),
    ],
)
@pytest.mark.usefixtures("pipx_temp_env")
def test_runpip_ignores_unavailable_man_section_when_apps_are_unchanged(
    pip_args: list[str], capfd: pytest.CaptureFixture[str]
) -> None:
    assert not run_pipx_cli(["install", "pycowsay"])
    capfd.readouterr()
    (CTX.man_dir / "man1").touch()

    assert not run_pipx_cli(["runpip", "pycowsay", *pip_args])

    assert "pycowsay" in capfd.readouterr().out


@pytest.mark.usefixtures("pipx_temp_env")
def test_runpip_install_keeps_launchers_without_metadata() -> None:
    assert not run_pipx_cli(["install", "pycowsay"])
    metadata: Final[Path] = CTX.venvs / "pycowsay" / PIPX_INFO_FILENAME
    metadata.unlink()

    assert not run_pipx_cli(["runpip", "pycowsay", "install", "--upgrade", "pycowsay"])

    assert (metadata.exists(), (CTX.bin_dir / app_name("pycowsay")).is_file()) == (False, True)


@pytest.mark.parametrize(
    ("backend", "option_args"),
    [
        pytest.param("pip", (), id="pip-no-option"),
        pytest.param("pip", ("--only-binary", "empty-project"), id="pip-only-binary"),
        pytest.param("pip", ("--no-binary", "empty-project"), id="pip-no-binary"),
        pytest.param("pip", ("--proxy", "empty-project"), id="pip-proxy"),
        pytest.param("pip", ("--only-bin", "empty-project"), id="pip-only-binary-abbreviated"),
        pytest.param("pip", ("--pre",), id="pip-pre-flag-prefixes-prefix"),
        pytest.param("pip", ("--no-build-iso",), id="pip-no-build-isolation-abbreviated"),
        pytest.param("uv", ("-P", "empty-project"), id="uv-upgrade-package"),
        pytest.param("uv", ("--refresh",), id="uv-refresh-flag-prefixes-refresh-package"),
        pytest.param("uv", ("--no-sources",), id="uv-no-sources-flag-prefixes-no-sources-package"),
    ],
)
@pytest.mark.usefixtures("pipx_temp_env")
def test_runpip_install_refreshes_main_package_metadata(
    empty_project: Path, empty_project_wheel: Path, backend: str, option_args: tuple[str, ...]
) -> None:
    assert not run_pipx_cli(["install", "--backend", backend, "--editable", str(empty_project)])

    metadata_path: Final[Path] = CTX.venvs / "empty-project" / "pipx_metadata.json"
    before = json.loads(metadata_path.read_text())["main_package"]
    assert (before["package_or_url"], before["pip_args"]) == (str(empty_project.resolve()), ["--editable"])

    assert not run_pipx_cli([
        "runpip",
        "empty-project",
        "install",
        "--force-reinstall",
        *option_args,
        str(empty_project_wheel),
    ])

    after = json.loads(metadata_path.read_text())["main_package"]
    assert (after["package_or_url"], after["pip_args"]) == (str(empty_project_wheel.resolve()), [])


@pytest.mark.parametrize(
    "editable_args",
    [
        pytest.param(("--edit", "{project}"), id="abbreviated"),
        pytest.param(("--edit={project}",), id="abbreviated-attached"),
        pytest.param(("--editable={project}",), id="attached"),
        pytest.param(("-qe", "{project}"), id="clustered"),
        pytest.param(("-e{project}",), id="short-attached"),
    ],
)
@pytest.mark.usefixtures("pipx_temp_env")
def test_runpip_install_records_editable_spelling(
    empty_project: Path, empty_project_wheel: Path, editable_args: tuple[str, ...]
) -> None:
    assert not run_pipx_cli(["install", str(empty_project_wheel)])

    assert not run_pipx_cli([
        "runpip",
        "empty-project",
        "install",
        *(arg.format(project=empty_project) for arg in editable_args),
    ])

    main_package: Final[PackageInfo] = PipxMetadata(CTX.venvs / "empty-project").main_package
    assert (main_package.package_or_url, main_package.pip_args) == (str(empty_project.resolve()), ["--editable"])


@pytest.mark.parametrize(
    "backend",
    [
        pytest.param("pip", id="pip"),
        pytest.param("uv", id="uv", marks=pytest.mark.skipif(shutil.which("uv") is None, reason="uv is not installed")),
    ],
)
@pytest.mark.usefixtures("pipx_temp_env")
def test_runpip_install_removes_dropped_app(two_app_project: Path, backend: str) -> None:
    assert not run_pipx_cli(["install", "--backend", backend, str(two_app_project)])
    assert (CTX.bin_dir / app_name("empty-project-extra")).is_file()
    drop_extra_app(two_app_project)
    (CTX.man_dir / "man1").touch()

    assert not run_pipx_cli(["runpip", "empty-project", "install", "--upgrade", str(two_app_project)])

    main_package: Final[PackageInfo] = PipxMetadata(CTX.venvs / "empty-project").main_package
    assert (main_package.apps_to_expose, sorted(path.name for path in CTX.bin_dir.iterdir())) == (
        [app_name("empty-project")],
        [app_name("empty-project")],
    )


@SKIP_IF_WINDOWS
@pytest.mark.parametrize(
    ("app_names", "suffix", "exposed_names"),
    [
        pytest.param(
            ("empty-project.py", "empty-project-extra.py"),
            "@tag",
            ("empty-project@tag.py", "empty-project-extra@tag.py"),
            id="legacy-names",
        ),
        pytest.param(("tool.py2", "tool2.py"), "2", ("tool.py22", "tool2.py2"), id="legacy-name-collision"),
        pytest.param(("tool2.py", "tool.py2"), "2", ("tool22.py", "tool2.py2"), id="current-name-collision"),
    ],
)
@pytest.mark.usefixtures("pipx_temp_env")
def test_runpip_install_removes_only_dropped_suffixed_links(
    two_app_project: Path, app_names: tuple[str, str], suffix: str, exposed_names: tuple[str, str]
) -> None:
    pyproject: Final[Path] = two_app_project / "pyproject.toml"
    retained_app, dropped_app = app_names
    extra_entry: Final[str] = f'scripts."{dropped_app}" = "empty_project.main:cli"\n'
    pyproject.write_text(
        pyproject
        .read_text(encoding="utf-8")
        .replace('scripts.empty-project-extra = "empty_project.main:cli"\n', extra_entry)
        .replace("scripts.empty-project =", f'scripts."{retained_app}" ='),
        encoding="utf-8",
    )
    assert not run_pipx_cli(["install", f"--suffix={suffix}", str(two_app_project)])
    retained: Final[Path] = (CTX.bin_dir / f"{retained_app}{suffix}").rename(CTX.bin_dir / exposed_names[0])
    dropped: Final[Path] = (CTX.bin_dir / f"{dropped_app}{suffix}").rename(CTX.bin_dir / exposed_names[1])
    pyproject.write_text(
        pyproject
        .read_text(encoding="utf-8")
        .replace('version = "0.1.0"', 'version = "0.2.0"')
        .replace(extra_entry, ""),
        encoding="utf-8",
    )

    assert not run_pipx_cli(["runpip", f"empty-project{suffix}", "install", "--upgrade", str(two_app_project)])

    assert (retained.is_file(), file_or_symlink(dropped)) == (True, False)


@SKIP_IF_WINDOWS
@pytest.mark.usefixtures("pipx_temp_env")
def test_runpip_preserves_a_replaced_link_to_another_app_in_the_environment(two_app_project: Path) -> None:
    assert not run_pipx_cli(["install", str(two_app_project)])
    replacement: Final[Path] = CTX.bin_dir / "empty-project-extra"
    original: Final[Path] = (CTX.bin_dir / "empty-project").resolve()
    replacement.unlink()
    replacement.symlink_to(original)
    drop_extra_app(two_app_project)

    assert not run_pipx_cli(["runpip", "empty-project", "install", "--upgrade", str(two_app_project)])

    assert replacement.readlink() == original


@pytest.mark.parametrize(
    ("editable_args", "fragment", "recorded_args"),
    [
        pytest.param((), "", [], id="non-editable"),
        pytest.param(("-e",), "#egg=Empty_Project", ["--editable"], id="editable-egg"),
    ],
)
@pytest.mark.usefixtures("pipx_temp_env")
def test_runpip_records_an_opaque_vcs_source(
    two_app_project: Path, editable_args: tuple[str, ...], fragment: str, recorded_args: list[str]
) -> None:
    project: Final[Path] = two_app_project.rename(two_app_project.with_name("project with space"))
    assert not run_pipx_cli(["install", "--backend", "pip", str(project)])
    drop_extra_app(project)
    spec: Final[str] = f"{local_git_spec(project)}@pipx-test{fragment}"

    assert not run_pipx_cli(["runpip", "empty-project", "install", "--force-reinstall", *editable_args, spec])

    main_package: Final[PackageInfo] = PipxMetadata(CTX.venvs / "empty-project").main_package
    assert (
        main_package.package_or_url,
        main_package.pip_args,
        file_or_symlink(CTX.bin_dir / app_name("empty-project-extra")),
    ) == (
        spec,
        recorded_args,
        False,
    )


@pytest.mark.usefixtures("pipx_temp_env")
def test_runpip_updates_source_when_pip_skips_an_archive_requirement(
    empty_project: Path, empty_project_wheel: Path
) -> None:
    assert not run_pipx_cli(["install", "--backend", "pip", str(empty_project)])

    assert not run_pipx_cli([
        "runpip",
        "empty-project",
        "install",
        "--force-reinstall",
        "compat.zip==1; python_version < '3'",
        str(empty_project_wheel),
    ])

    assert PipxMetadata(CTX.venvs / "empty-project").main_package.package_or_url == str(empty_project_wheel)


@pytest.mark.parametrize(
    "origin",
    [pytest.param("archive", id="local-archive"), pytest.param("git", id="local-git")],
)
@pytest.mark.usefixtures("pipx_temp_env")
def test_runpip_records_opaque_source_alongside_index_install(
    tmp_path: Path, empty_project_wheel: Path, runpip_source: str
) -> None:
    wheel = write_wheel(tmp_path, "plug", "0.1.0")
    assert not run_pipx_cli(["install", "--backend", "pip", str(empty_project_wheel)])
    assert not run_pipx_cli(["inject", "empty-project", str(wheel)])

    assert not run_pipx_cli([
        "runpip",
        "empty-project",
        "install",
        "--force-reinstall",
        "--find-links",
        str(tmp_path),
        runpip_source,
        "plug",
    ])

    metadata = PipxMetadata(CTX.venvs / "empty-project")
    assert (metadata.main_package.package_or_url, metadata.injected_packages["plug"].package_or_url) == (
        runpip_source,
        "plug",
    )


@pytest.mark.usefixtures("pipx_temp_env")
def test_runpip_ignores_dependency_with_truncated_recorded_url(
    tmp_path: Path, empty_project_wheel: Path, make_project_with_dependency: Callable[[str], Path]
) -> None:
    wheel = write_wheel(tmp_path, "plug", "0.1.0")
    assert not run_pipx_cli(["install", "--backend", "pip", str(empty_project_wheel)])
    assert not run_pipx_cli(["inject", "empty-project", str(wheel)])
    venv = Venv(CTX.venvs / "empty-project")
    (distribution,) = venv.distribution_records({"plug"})
    (distribution / "direct_url.json").write_text('{"url": "http://[::1", "dir_info": {}}', encoding="utf-8")
    source = local_git_spec(make_project_with_dependency("plug==0.1.0"))

    # An in-place pip install leaves the dependency's existing direct_url.json on disk.
    assert not run_pipx_cli([
        "runpip",
        "empty-project",
        "install",
        "--ignore-installed",
        "--find-links",
        str(tmp_path),
        source,
    ])

    metadata = PipxMetadata(venv.root)
    assert (metadata.main_package.package_or_url, metadata.injected_packages["plug"].package_or_url) == (
        source,
        str(wheel),
    )


@pytest.fixture
def runpip_source(origin: str, empty_project: Path) -> str:
    if origin == "git":
        return f"{local_git_spec(empty_project)}@pipx-test"
    return shutil.make_archive(str(empty_project.parent / "source"), "zip", empty_project.parent, empty_project.name)


@pytest.mark.parametrize(
    "layout",
    [pytest.param("directories", id="subdirectories"), pytest.param("revisions", id="revisions")],
)
@pytest.mark.usefixtures("pipx_temp_env")
def test_runpip_matches_packages_from_same_repository(
    tmp_path: Path, empty_project_wheel: Path, vcs_specs: tuple[str, str]
) -> None:
    assert not run_pipx_cli(["install", "--backend", "pip", str(empty_project_wheel)])
    assert not run_pipx_cli(["inject", "empty-project", str(write_wheel(tmp_path, "plug", "0.1.0"))])
    main_spec, plug_spec = vcs_specs
    assert not run_pipx_cli(["runpip", "empty-project", "install", "--force-reinstall", main_spec, plug_spec])

    metadata: Final[PipxMetadata] = PipxMetadata(CTX.venvs / "empty-project")
    assert (metadata.main_package.package_or_url, metadata.injected_packages["plug"].package_or_url) == (
        main_spec,
        plug_spec,
    )


@pytest.fixture
def vcs_specs(layout: str, empty_project: Path, tmp_path: Path) -> tuple[str, str]:
    if layout == "directories":
        repository = tmp_path / "repo"
        repository.mkdir()
        plug = shutil.copytree(empty_project.rename(repository / "main"), repository / "plug")
    else:
        local_git_spec(empty_project)
        repository = plug = empty_project

    (plug / "empty_project").rename(plug / "plug")
    pyproject = plug / "pyproject.toml"
    pyproject.write_text(
        pyproject.read_text(encoding="utf-8").replace("empty-project", "plug").replace("empty_project", "plug"),
        encoding="utf-8",
    )
    source = local_git_spec(repository)
    if layout == "directories":
        return f"{source}@pipx-test#subdirectory=main", f"{source}@pipx-test#subdirectory=plug"
    return f"{source}@pipx-test~1", f"{source}@pipx-test"


@pytest.mark.usefixtures("pipx_temp_env")
def test_runpip_keeps_personal_replacement_for_dropped_app(two_app_project: Path) -> None:
    assert not run_pipx_cli(["install", str(two_app_project)])
    extra: Final[Path] = CTX.bin_dir / app_name("empty-project-extra")
    extra.unlink()
    extra.write_bytes(b"personal command")
    drop_extra_app(two_app_project)

    assert not run_pipx_cli(["runpip", "empty-project", "install", "--upgrade", str(two_app_project)])

    assert (PipxMetadata(CTX.venvs / "empty-project").main_package.apps_to_expose, extra.read_bytes()) == (
        [app_name("empty-project")],
        b"personal command",
    )


@pytest.mark.usefixtures("pipx_temp_env")
def test_runpip_removes_a_dropped_static_launcher_copy(two_app_project: Path, mocker: MockerFixture) -> None:
    mocker.patch.object(common, "can_symlink", autospec=True, return_value=False)
    assert not run_pipx_cli(["install", str(two_app_project)])
    venv: Final[Venv] = Venv(CTX.venvs / "empty-project")
    name: Final[str] = app_name("empty-project-extra")
    source: Final[Path] = venv.bin_path / name
    destination: Final[Path] = CTX.bin_dir / name
    source.write_bytes(b"example launcher\n")
    assert not common.expose_resources_globally("app", CTX.bin_dir, [source], force=False)
    drop_extra_app(two_app_project)

    assert not run_pipx_cli(["runpip", "empty-project", "install", "--upgrade", str(two_app_project)])

    assert not file_or_symlink(destination)


_NEW_INDEX: Final[tuple[str, ...]] = ("--no-index", "--find-links", "{new}")


def test_runpip_rejects_empty_find_links_before_install(
    installed_pycowsay: Path, mocker: MockerFixture, capsys: pytest.CaptureFixture[str]
) -> None:
    installer = mocker.patch("pipx.backends.pip.PipBackend.run_raw_pip", autospec=True)

    assert run_pipx_cli(["runpip", installed_pycowsay.name, "install", "--find-links=", "pycowsay"]) == 1

    assert "--find-links is empty. Pass a path or leave the option out." in capsys.readouterr().err
    installer.assert_not_called()


def test_runpip_keeps_pip_short_option_literal_equals(
    installed_pycowsay: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, mocker: MockerFixture
) -> None:
    monkeypatch.chdir(tmp_path)
    installer = mocker.spy(Venv, "run_pip_get_exit_code")
    backend_args: Final[list[str]] = ["install", "--force-reinstall", "-qf=", "pycowsay"]

    assert not run_pipx_cli(["runpip", installed_pycowsay.name, *backend_args])

    installer.assert_called_once()
    assert installer.call_args.args[1] == backend_args
    assert PipxMetadata(installed_pycowsay).main_package.pip_args == ["-f", str(tmp_path.resolve() / "=")]


def test_runpip_dry_run_preserves_main_package_source(installed_pycowsay: Path, tmp_path: Path) -> None:
    original: Final[PackageInfo] = PipxMetadata(installed_pycowsay).main_package

    assert not run_pipx_cli([
        "runpip",
        installed_pycowsay.name,
        "install",
        "--dry-run",
        f"--find-links={tmp_path}",
        "pycowsay",
    ])

    assert PipxMetadata(installed_pycowsay).main_package == original


@pytest.mark.parametrize("backend", [pytest.param("pip", id="pip"), pytest.param("uv", id="uv")])
@pytest.mark.parametrize(
    ("install_args", "runpip_args", "expected"),
    [
        pytest.param((), (*_NEW_INDEX, "empty-project"), _NEW_INDEX, id="record"),
        pytest.param(("--pip-args=--find-links {old}",), (*_NEW_INDEX, "empty-project"), _NEW_INDEX, id="replace"),
        pytest.param(("--pip-args=--find-links {old}",), ("{wheel}",), ("--find-links", "{old}"), id="keep"),
    ],
)
@pytest.mark.usefixtures("pipx_temp_env")
def test_runpip_install_records_index_options(
    empty_project: Path,
    empty_project_wheel: Path,
    *,
    backend: str,
    install_args: tuple[str, ...],
    runpip_args: tuple[str, ...],
    expected: tuple[str, ...],
) -> None:
    links: Final[dict[str, str]] = {
        "old": str(empty_project.parent),
        "new": str(empty_project_wheel.parent),
        "wheel": str(empty_project_wheel),
    }

    def fill(args: tuple[str, ...]) -> list[str]:
        return [arg.format_map(links) for arg in args]

    assert not run_pipx_cli(["install", "--backend", backend, *fill(install_args), "--editable", str(empty_project)])

    assert not run_pipx_cli(["runpip", "empty-project", "install", "--force-reinstall", *fill(runpip_args)])

    assert PipxMetadata(CTX.venvs / "empty-project").main_package.pip_args == fill(expected)


@pytest.mark.parametrize(
    ("backend", "connection"),
    [
        pytest.param("pip", ("--trusted-host", "index.example"), id="trusted-host"),
        pytest.param("pip", ("--keyring-provider", "disabled"), id="keyring"),
        pytest.param("uv", ("--index-strategy", "first-index"), id="strategy"),
        pytest.param("uv", ("--allow-insecure-host", "index.example"), id="allow-host"),
    ],
)
@pytest.mark.usefixtures("pipx_temp_env")
def test_runpip_connection_options_keep_wheelhouse_for_reinstall(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, backend: str, connection: tuple[str, str]
) -> None:
    wheelhouse: Final[Path] = tmp_path / "wheelhouse"
    write_wheel(wheelhouse, "recordedsource", "1.0")
    assert not run_pipx_cli([
        "install",
        "--backend",
        backend,
        f"--pip-args=--find-links {wheelhouse.as_uri()}",
        "recordedsource",
    ])
    with monkeypatch.context() as env:
        env.setenv("PIP_FIND_LINKS", wheelhouse.as_uri())
        env.setenv("UV_FIND_LINKS", wheelhouse.as_uri())
        assert not run_pipx_cli([
            "runpip",
            "recordedsource",
            "install",
            "--force-reinstall",
            *connection,
            "recordedsource",
        ])

    assert PipxMetadata(CTX.venvs / "recordedsource").main_package.pip_args == [
        "--find-links",
        wheelhouse.as_uri(),
        *connection,
    ]
    assert not run_pipx_cli(["reinstall", "recordedsource"])


@pytest.mark.usefixtures("pipx_temp_env")
def test_runpip_install_drops_editable_with_value_from_recorded_pip_args(empty_project_wheel: Path) -> None:
    assert not run_pipx_cli(["install", str(empty_project_wheel)])
    metadata_path: Final[Path] = CTX.venvs / "empty-project" / "pipx_metadata.json"
    metadata = json.loads(metadata_path.read_text(encoding="utf-8"))
    metadata["main_package"]["pip_args"] = ["--editable", "--pre"]
    metadata_path.write_text(json.dumps(metadata), encoding="utf-8")

    assert not run_pipx_cli(["runpip", "empty-project", "install", "--force-reinstall", str(empty_project_wheel)])

    assert PipxMetadata(CTX.venvs / "empty-project").main_package.pip_args == []


@pytest.mark.parametrize(
    "backend",
    [
        pytest.param("pip", id="pip"),
        pytest.param("uv", id="uv", marks=pytest.mark.skipif(shutil.which("uv") is None, reason="uv is not installed")),
    ],
)
@pytest.mark.usefixtures("pipx_temp_env")
def test_runpip_resolves_relative_paths_in_working_directory(
    empty_project_wheel: Path, local_extras_wheel: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, backend: str
) -> None:
    assert not run_pipx_cli(["install", "--backend", backend, str(empty_project_wheel)])
    # a wheel's data files unpack into the venv root, so a file there must not stand in for the user's
    (CTX.venvs / "empty-project" / "requirements.txt").write_text("picked-by-an-installed-wheel\n")
    (tmp_path / "requirements.txt").write_text(f"{local_extras_wheel}\n")
    monkeypatch.chdir(tmp_path)

    assert not run_pipx_cli(["runpip", "empty-project", "install", "-r", "requirements.txt"])

    assert "repeatme" in Venv(CTX.venvs / "empty-project").list_installed_packages()


@pytest.mark.parametrize(
    "find_links_args",
    [
        pytest.param(("-f", "wheels"), id="short"),
        pytest.param(("-fwheels",), id="short-attached"),
        pytest.param(("--find-links", "./wheels"), id="long"),
        pytest.param(("--find-links=wheels",), id="long-attached"),
    ],
)
@pytest.mark.usefixtures("pipx_temp_env")
def test_runpip_relative_find_links_survive_reinstall(
    empty_project_wheel: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, find_links_args: tuple[str, ...]
) -> None:
    assert not run_pipx_cli(["install", str(empty_project_wheel)])
    (wheels := tmp_path / "wheels").mkdir()
    shutil.copy2(empty_project_wheel, wheels)
    monkeypatch.chdir(tmp_path)
    assert not run_pipx_cli(["runpip", "empty-project", "install", "--no-index", *find_links_args, "empty-project"])
    monkeypatch.chdir(CTX.home)

    assert not run_pipx_cli(["reinstall", "empty-project"])


@pytest.mark.skipif(shutil.which("uv") is None, reason="uv is not installed")
@pytest.mark.usefixtures("pipx_temp_env")
@pytest.mark.parametrize(
    ("operand", "recorded"),
    [
        pytest.param("./{filename}", "{absolute}", id="bare"),
        pytest.param("cwdprobe @ ./{filename}", "cwdprobe @ {uri}", id="named"),
    ],
)
def test_runpip_uv_records_relative_wheel_and_config_under_directory(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, operand: str, recorded: str
) -> None:
    assert not run_pipx_cli(["install", "--backend", "uv", str(write_wheel(tmp_path, "cwdprobe", "1.0"))])
    work: Final[Path] = tmp_path / "work"
    wheel: Final[Path] = write_wheel(work, "cwdprobe", "2.0")
    (work / "uv.toml").write_text("offline = true\n", encoding="utf-8")
    monkeypatch.chdir(tmp_path)

    assert not run_pipx_cli([
        "runpip",
        "cwdprobe",
        "install",
        "--force-reinstall",
        "--directory",
        "work",
        "--config-file",
        "uv.toml",
        operand.format(filename=wheel.name),
    ])

    package: Final[PackageInfo] = PipxMetadata(CTX.venvs / "cwdprobe").main_package
    assert (package.package_version, package.package_or_url, package.pip_args) == (
        "2.0",
        recorded.format(absolute=wheel.resolve(), uri=wheel.resolve().as_uri()),
        ["--directory", str(work.resolve()), "--config-file", str((work / "uv.toml").resolve())],
    )
