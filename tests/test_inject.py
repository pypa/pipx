from __future__ import annotations

import json
import logging
import re
import shutil
import subprocess
import textwrap
from dataclasses import replace
from pathlib import Path
from typing import TYPE_CHECKING, Final

import pytest
from packaging.utils import canonicalize_name

from harness import (
    PIPX_METADATA_LEGACY_VERSIONS,
    SKIP_IF_WINDOWS,
    app_name,
    mock_legacy_venv,
    module_version,
    run_pipx_cli,
    write_wheel,
)
from package_info import PKG
from pipx.paths import CTX
from pipx.pipx_metadata_file import PackageInfo, PipxMetadata
from pipx.redact import redact_url_credentials
from pipx.venv import Venv

if TYPE_CHECKING:
    from collections.abc import Callable

    from pytest_mock import MockerFixture


@pytest.mark.parametrize("backend", [pytest.param("pip", id="pip"), pytest.param("uv", id="uv")])
@pytest.mark.usefixtures("pipx_temp_env")
def test_inject_after_removing_the_installed_tools_wheel(tmp_path: Path, backend: str) -> None:
    tool: Final[Path] = write_wheel(tmp_path, "tool", "1.0", provides_extra=("docs",))
    plugin: Final[Path] = write_wheel(tmp_path, "plugin", "1.0")
    assert not run_pipx_cli(["install", "--backend", backend, f"{tool}[docs]"])
    tool.unlink()

    assert not run_pipx_cli(["inject", "tool", str(plugin)])
    assert PipxMetadata(CTX.venvs / "tool").injected_packages["plugin"].package_version == "1.0"


@pytest.mark.usefixtures("installed_pycowsay")
def test_inject_json(capsys: pytest.CaptureFixture[str]) -> None:
    assert not run_pipx_cli(["inject", "--output", "json", "pycowsay", PKG["black"]["spec"]])

    captured = capsys.readouterr()
    assert (json.loads(captured.out), captured.err) == (
        {
            "command": ["inject"],
            "data": {
                "packages": [
                    {
                        "environment": "pycowsay",
                        "location": str(CTX.venvs / "pycowsay"),
                        "package": "black",
                        "status": "injected",
                        "version": "22.8.0",
                    }
                ],
                "skipped": [],
            },
            "pipx_result_version": "1",
            "errors": [],
            "exit_code": 0,
            "status": "success",
        },
        "",
    )


@pytest.mark.usefixtures("pipx_temp_env")
def test_inject_json_reports_locked_environment(
    make_pylock: Callable[[str, str], Path],
    capsys: pytest.CaptureFixture[str],
) -> None:
    lock_file: Final[Path] = make_pylock("pycowsay", "0.0.0.2")
    assert not run_pipx_cli(["install", "--lock", str(lock_file), "pycowsay"])
    capsys.readouterr()

    assert run_pipx_cli(["inject", "--output", "json", "pycowsay", "black"])

    captured = capsys.readouterr()
    assert (json.loads(captured.out), captured.err) == (
        {
            "command": ["inject"],
            "data": {"packages": [], "skipped": []},
            "errors": [
                {
                    "code": "package_inject_failed",
                    "environment": "pycowsay",
                    "message": (
                        f"Cannot inject into locked environment pycowsay. Update {lock_file} "
                        "and run `pipx reinstall pycowsay`."
                    ),
                    "package": "black",
                }
            ],
            "exit_code": 1,
            "pipx_result_version": "1",
            "status": "error",
        },
        "",
    )


@pytest.mark.usefixtures("installed_pycowsay")
def test_inject_json_reports_already_installed(
    capsys: pytest.CaptureFixture[str],
) -> None:
    assert not run_pipx_cli(["inject", "pycowsay", PKG["black"]["spec"]])
    capsys.readouterr()

    assert not run_pipx_cli(["inject", "--output", "json", "pycowsay", PKG["black"]["spec"]])

    captured = capsys.readouterr()
    assert (json.loads(captured.out), captured.err) == (
        {
            "command": ["inject"],
            "data": {
                "packages": [],
                "skipped": [
                    {
                        "environment": "pycowsay",
                        "package": "black",
                        "reason": "already-installed",
                    }
                ],
            },
            "pipx_result_version": "1",
            "errors": [],
            "exit_code": 0,
            "status": "success",
        },
        "",
    )


@pytest.mark.usefixtures("installed_pycowsay")
def test_inject_json_reports_partial_failure(
    empty_project: Path,
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    missing_project: Final[Path] = tmp_path / "missing-project"
    assert run_pipx_cli(["inject", "--output", "json", "pycowsay", str(empty_project), str(missing_project)])

    captured = capsys.readouterr()
    assert (
        captured.err,
        json.loads(captured.out),
    ) == (
        "",
        {
            "command": ["inject"],
            "data": {
                "packages": [
                    {
                        "environment": "pycowsay",
                        "location": str(CTX.venvs / "pycowsay"),
                        "package": "empty-project",
                        "status": "injected",
                        "version": "0.1.0",
                    }
                ],
                "skipped": [],
            },
            "errors": [
                {
                    "code": "package_inject_failed",
                    "environment": "pycowsay",
                    "message": f"{missing_project} does not exist",
                    "package": str(missing_project),
                }
            ],
            "exit_code": 1,
            "pipx_result_version": "1",
            "status": "partial",
        },
    )


@pytest.mark.usefixtures("installed_pycowsay")
def test_inject_json_reports_no_packages(
    capsys: pytest.CaptureFixture[str],
) -> None:
    assert run_pipx_cli(["inject", "--output", "json", "pycowsay"])

    captured = capsys.readouterr()
    assert (json.loads(captured.out), captured.err) == (
        {
            "command": ["inject"],
            "data": {"packages": [], "skipped": []},
            "errors": [
                {
                    "code": "package_inject_failed",
                    "environment": "pycowsay",
                    "message": "No packages to inject; pass a package spec or --requirement.",
                    "package": None,
                }
            ],
            "exit_code": 1,
            "pipx_result_version": "1",
            "status": "error",
        },
        "",
    )


@pytest.mark.usefixtures("installed_pycowsay")
def test_inject_quiet(capsys: pytest.CaptureFixture[str]) -> None:
    assert not run_pipx_cli(["inject", "-qq", "pycowsay", "black"])

    captured = capsys.readouterr()
    assert (
        "injected package" not in captured.out,
        "done!" not in captured.err,
    ) == (True, True)


@pytest.mark.usefixtures("installed_pycowsay")
def test_inject_warns_system_site_packages_is_ignored(caplog: pytest.LogCaptureFixture) -> None:
    assert not run_pipx_cli(["inject", "pycowsay", PKG["black"]["spec"], "--system-site-packages"])

    assert any(
        record.levelno == logging.WARNING and "Ignoring --system-site-packages" in record.getMessage()
        for record in caplog.records
    )


@pytest.mark.usefixtures("pipx_temp_env")
def test_inject_rejects_pylock(
    make_pylock: Callable[[str, str], Path],
    capsys: pytest.CaptureFixture[str],
) -> None:
    lock_file: Final[Path] = make_pylock("pycowsay", "0.0.0.2")
    assert not run_pipx_cli(["install", "--lock", str(lock_file), "pycowsay"])
    capsys.readouterr()

    assert run_pipx_cli(["inject", "pycowsay", "black"])

    error: Final[str] = " ".join(capsys.readouterr().err.split())
    assert (
        "Cannot inject into locked environment pycowsay" in error and "`pipx reinstall pycowsay`" in error,
        PipxMetadata(CTX.venvs / "pycowsay").injected_packages,
    ) == (True, {})


_INJECTED_PACKAGE_PATTERN: Final[re.Pattern[str]] = re.compile(r"injected package (.+?) into venv pycowsay")


# also checks that the packages other tests inject install on their own
@pytest.mark.parametrize(
    "pkg_spec",
    [
        pytest.param(PKG["black"]["spec"], id="black"),
        pytest.param(PKG["nox"]["spec"], id="nox"),
        pytest.param(PKG["pylint"]["spec"], id="pylint"),
        pytest.param("jaraco.clipboard==2.0.1", id="dotted-name"),
    ],
)
@pytest.mark.usefixtures("pipx_temp_env")
def test_inject_single_package(
    capsys: pytest.CaptureFixture[str],
    caplog: pytest.LogCaptureFixture,
    pkg_spec: str,
) -> None:
    assert not run_pipx_cli(["install", "pycowsay"])

    assert not run_pipx_cli(["inject", "pycowsay", pkg_spec])

    assert (
        f"Injecting packages: {[pkg_spec]!r}" in caplog.text,
        set(_INJECTED_PACKAGE_PATTERN.findall(capsys.readouterr().out)),
    ) == (True, {pkg_spec.split("=", 1)[0].replace(".", "-")})


@pytest.mark.parametrize(
    ("backend", "suffix"),
    [
        pytest.param("pip", "", id="pip"),
        pytest.param(
            "uv",
            "_x",
            id="uv",
            marks=pytest.mark.skipif(shutil.which("uv") is None, reason="uv binary not on PATH"),
        ),
    ],
)
@pytest.mark.usefixtures("pipx_temp_env")
def test_inject_main_package_extra(
    local_extras_wheel: Path,
    capsys: pytest.CaptureFixture[str],
    backend: str,
    suffix: str,
) -> None:
    assert not run_pipx_cli(["install", str(local_extras_wheel), "--backend", backend, f"--suffix={suffix}"])
    venv_dir: Final[Path] = CTX.venvs / canonicalize_name(f"repeatme{suffix}")
    environment: Final[str | None] = PipxMetadata(venv_dir).environment
    assert environment is not None
    assert not run_pipx_cli(["inject", environment, f"{local_extras_wheel}[cow]", "--backend", backend])
    assert not run_pipx_cli(["reinstall", environment])

    output: Final[str] = subprocess.run(
        [CTX.bin_dir / app_name(f"repeatme{suffix}"), "hello"],
        capture_output=True,
        text=True,
        check=True,
    ).stdout
    capsys.readouterr()
    assert not run_pipx_cli(["list", "--include-injected"])
    list_output: Final[str] = capsys.readouterr().out
    assert (
        "In cow, you said:" in output,
        "injected in venv" in list_output,
        environment,
    ) == (True, False, venv_dir.name)


@pytest.mark.parametrize(
    ("installed", "injected", "recorded"),
    [
        pytest.param("{wheel}", "repeatme[cow]", "{wheel}[cow]", id="by-name"),
        pytest.param("{wheel}", "RepeatMe[cow]", "{wheel}[cow]", id="by-unnormalized-name"),
        pytest.param("{wheel}[tools]", "repeatme[cow]", "{wheel}[cow,tools]", id="merges-recorded-extras"),
        pytest.param("{wheel}[tools]", "{wheel}[cow]", "{wheel}[cow,tools]", id="by-recorded-path"),
        pytest.param("{uri}", "repeatme[cow] @ {uri}", "repeatme[cow] @ {uri}", id="by-recorded-url"),
    ],
)
@pytest.mark.usefixtures("pipx_temp_env")
def test_inject_main_package_extra_keeps_recorded_source(
    local_extras_wheel: Path, installed: str, injected: str, recorded: str
) -> None:
    sources: Final[dict[str, str]] = {"wheel": str(local_extras_wheel), "uri": local_extras_wheel.as_uri()}
    assert not run_pipx_cli(["install", installed.format_map(sources)])

    assert not run_pipx_cli(["inject", "repeatme", injected.format_map(sources)])

    assert PipxMetadata(CTX.venvs / "repeatme").main_package.package_or_url == recorded.format_map(sources)


@pytest.mark.parametrize(
    "injected",
    [pytest.param("repeatme[cow]==0.1", id="version"), pytest.param("repeatme[cow] @ {uri}", id="other-source")],
)
@pytest.mark.usefixtures("pipx_temp_env")
def test_inject_main_package_extra_with_other_source_needs_force(
    local_extras_wheel: Path, capsys: pytest.CaptureFixture[str], injected: str
) -> None:
    assert not run_pipx_cli(["install", str(local_extras_wheel)])
    capsys.readouterr()

    assert not run_pipx_cli(["inject", "repeatme", injected.format(uri=local_extras_wheel.as_uri())])

    assert (
        "Pass '--force' to force installation." in " ".join(capsys.readouterr().out.split()),
        PipxMetadata(CTX.venvs / "repeatme").main_package.package_or_url,
    ) == (True, str(local_extras_wheel))


@pytest.mark.usefixtures("pipx_temp_env")
def test_inject_main_package_extra_pip_args_keep_recorded_index(
    local_extras_wheel: Path, package_cache_dir: Path
) -> None:
    index_args: Final[list[str]] = ["--no-index", f"--find-links={package_cache_dir}"]
    assert not run_pipx_cli(["install", str(local_extras_wheel), f"--pip-args={' '.join(index_args)}"])

    assert not run_pipx_cli(["inject", "repeatme", "repeatme[cow]", "--pip-args=--no-cache-dir"])

    assert PipxMetadata(CTX.venvs / "repeatme").main_package.pip_args == [*index_args, "--no-cache-dir"]


@pytest.mark.usefixtures("pipx_temp_env")
def test_inject_main_package_extra_missing_recorded_source(
    local_extras_wheel: Path, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    wheel: Final[Path] = Path(shutil.copy(local_extras_wheel, tmp_path))
    assert not run_pipx_cli(["install", str(wheel)])
    wheel.unlink()
    capsys.readouterr()

    assert run_pipx_cli(["inject", "repeatme", "repeatme[cow]"])

    assert f"Therecordedsource{wheel}of'repeatme'nolongerexists." in "".join(capsys.readouterr().err.split())


@SKIP_IF_WINDOWS
@pytest.mark.usefixtures("pipx_temp_env", "capsys")
def test_inject_simple_global() -> None:
    assert not run_pipx_cli(["install", "--global", "pycowsay"])
    assert not run_pipx_cli(["inject", "--global", "pycowsay", PKG["pbr"]["spec"]])


@pytest.mark.parametrize(
    "metadata_version", [version for version in PIPX_METADATA_LEGACY_VERSIONS if version is not None]
)
@pytest.mark.usefixtures("pipx_temp_env")
def test_inject_simple_legacy_venv(metadata_version: str) -> None:
    assert not run_pipx_cli(["install", "pycowsay"])
    mock_legacy_venv("pycowsay", metadata_version=metadata_version)

    assert not run_pipx_cli(["inject", "pycowsay", PKG["black"]["spec"]])


@pytest.mark.usefixtures("pipx_temp_env")
def test_inject_legacy_venv_without_metadata(capsys: pytest.CaptureFixture[str]) -> None:
    assert not run_pipx_cli(["install", "pycowsay"])
    mock_legacy_venv("pycowsay", metadata_version=None)

    assert run_pipx_cli(["inject", "pycowsay", PKG["black"]["spec"]])

    assert "Uninstall and install" in capsys.readouterr().err


@pytest.mark.usefixtures("pipx_temp_env", "capsys")
def test_inject_include_apps() -> None:
    assert not run_pipx_cli(["install", "pycowsay"])
    assert not run_pipx_cli(["inject", "pycowsay", PKG["black"]["spec"], "--include-deps"])

    assert not run_pipx_cli(["inject", "pycowsay", PKG["black"]["spec"], "--include-deps"])


@pytest.mark.usefixtures("pipx_temp_env")
def test_inject_include_apps_summary_lists_only_the_injected_package(capsys: pytest.CaptureFixture[str]) -> None:
    assert not run_pipx_cli(["install", "pycowsay"])
    capsys.readouterr()

    assert not run_pipx_cli(["inject", "pycowsay", PKG["black"]["spec"], "--include-apps"])

    listed: Final[set[str]] = {line.strip() for line in capsys.readouterr().out.splitlines()}
    assert (
        f"- {app_name('black')}" in listed,
        f"- {app_name('pycowsay')}" in listed,
        f"- {Path('man6', 'pycowsay.6')}" in listed,
    ) == (
        True,
        False,
        False,
    )


@pytest.mark.usefixtures("pipx_temp_env")
def test_inject_summary_reports_a_retained_launcher_as_unavailable(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    primary: Final[Path] = write_wheel(tmp_path, "tool", "1.0")
    injected: Final[Path] = write_wheel(tmp_path, "tool_x", "1.0")
    assert not run_pipx_cli(["install", str(primary), "--suffix=_x"])
    output_path: Final[Path] = CTX.bin_dir / app_name("tool_x")
    original: Final[bytes] = output_path.read_bytes()
    capsys.readouterr()

    assert not run_pipx_cli(["inject", "tool_x", str(injected), "--include-apps"])

    listed: Final[set[str]] = {line.strip() for line in capsys.readouterr().out.splitlines()}
    assert (
        output_path.read_bytes(),
        f"- {app_name('tool_x')}" in listed,
        f"- {app_name('tool_x')} (symlink missing or pointing to unexpected location)" in listed,
    ) == (original, False, True)


@pytest.mark.usefixtures("pipx_temp_env", "capsys")
def test_inject_include_apps_with_suffix() -> None:
    assert not run_pipx_cli(["install", "pycowsay", "--suffix=_x"])
    assert not run_pipx_cli(["inject", "pycowsay_x", PKG["black"]["spec"], "--include-deps"])

    assert run_pipx_cli(["inject", "pycowsay", PKG["black"]["spec"], "--include-deps"])
    assert not run_pipx_cli(["inject", "pycowsay_x", PKG["black"]["spec"], "--include-deps"])


@pytest.mark.usefixtures("pipx_temp_env")
def test_inject_path_recovers_built_name_from_the_direct_url_this_install_wrote(
    mocker: MockerFixture, empty_project_wheel: Path, project_ignoring_project_table: Path
) -> None:
    assert not run_pipx_cli(["install", "--backend", "pip", str(empty_project_wheel)])
    mocker.patch("pipx.commands.inject.package_name_from_spec", autospec=True, return_value="not-the-built-name")

    assert not run_pipx_cli([
        "inject",
        "--include-apps",
        "--backend",
        "pip",
        "empty-project",
        str(project_ignoring_project_table),
    ])

    assert (
        list(PipxMetadata(CTX.venvs / "empty-project").injected_packages),
        (CTX.bin_dir / app_name("realapp")).exists(),
    ) == (["real-pkg"], True)


@pytest.mark.usefixtures("pipx_temp_env")
def test_inject_local_project_uses_built_name_when_backend_ignores_project_table(
    empty_project_wheel: Path, project_ignoring_project_table: Path
) -> None:
    assert not run_pipx_cli(["install", "--backend", "pip", str(empty_project_wheel)])

    assert not run_pipx_cli(["inject", "--include-apps", "empty-project", str(project_ignoring_project_table)])

    assert (
        list(PipxMetadata(CTX.venvs / "empty-project").injected_packages),
        (CTX.bin_dir / app_name("realapp")).exists(),
    ) == (["real-pkg"], True)


@pytest.mark.usefixtures("pipx_temp_env")
def test_force_inject_opaque_plugin_resolves_dependencies_with_command_args(
    empty_project_wheel: Path, project_ignoring_project_table: Path, tmp_path: Path
) -> None:
    backend: Final[Path] = project_ignoring_project_table / "backend.py"
    backend.write_text(
        backend.read_text(encoding="utf-8").replace(
            r"Name: real-pkg\nVersion: 1.0\n", r"Name: real-pkg\nVersion: 1.0\nRequires-Dist: pycowsay==0.0.0.2\n"
        ),
        encoding="utf-8",
    )
    assert not run_pipx_cli([
        "install",
        "--backend",
        "pip",
        f'--pip-args=--no-index --find-links="{tmp_path}"',
        str(empty_project_wheel),
    ])

    assert not run_pipx_cli([
        "inject",
        "--force",
        "--include-deps",
        "--pip-args=--no-cache-dir",
        "empty-project",
        str(project_ignoring_project_table),
    ])

    injected = PipxMetadata(CTX.venvs / "empty-project").injected_packages["real-pkg"]
    assert (injected.pip_args, (CTX.bin_dir / app_name("pycowsay")).exists()) == (["--no-cache-dir"], True)


@pytest.mark.parametrize(
    "source", [pytest.param("{path}", id="unnamed"), pytest.param("real-pkg @ {uri}", id="named-reference")]
)
@pytest.mark.usefixtures("pipx_temp_env")
def test_force_inject_opaque_main_package_uses_recorded_index_for_build(
    project_ignoring_project_table: Path, tmp_path: Path, source: str
) -> None:
    wheelhouse: Final[Path] = tmp_path / "wheelhouse"
    write_wheel(wheelhouse, "probe_build_support", "1.0")
    pyproject: Final[Path] = project_ignoring_project_table / "pyproject.toml"
    pyproject.write_text(
        pyproject.read_text(encoding="utf-8").replace("requires = []", 'requires = ["probe-build-support==1.0"]'),
        encoding="utf-8",
    )
    assert not run_pipx_cli([
        "install",
        "--backend",
        "pip",
        f'--pip-args=--no-index --find-links="{wheelhouse}"',
        str(write_wheel(wheelhouse, "real_pkg", "0.1")),
    ])

    assert not run_pipx_cli([
        "inject",
        "--force",
        "real-pkg",
        source.format(path=project_ignoring_project_table, uri=project_ignoring_project_table.as_uri()),
    ])

    main = PipxMetadata(CTX.venvs / "real-pkg").main_package
    assert (main.package_version, main.pip_args) == ("1.0", ["--no-index", f"--find-links={wheelhouse.resolve()}"])


@pytest.mark.parametrize("backend", [pytest.param("pip", id="pip"), pytest.param("uv", id="uv")])
@pytest.mark.parametrize(
    "marker", [pytest.param("", id="no-marker"), pytest.param(" ; python_version < '0'", id="marker")]
)
@pytest.mark.usefixtures("pipx_temp_env")
def test_force_inject_named_reference_uses_command_index_for_plugin_build(
    empty_project_wheel: Path, project_ignoring_project_table: Path, tmp_path: Path, backend: str, marker: str
) -> None:
    pyproject: Final[Path] = project_ignoring_project_table / "pyproject.toml"
    pyproject.write_text(
        pyproject.read_text(encoding="utf-8").replace("requires = []", 'requires = ["pycowsay==0.0.0.2"]'),
        encoding="utf-8",
    )
    assert not run_pipx_cli([
        "install",
        "--backend",
        backend,
        f'--pip-args=--no-index --find-links="{tmp_path}"',
        str(empty_project_wheel),
    ])

    assert not run_pipx_cli([
        "inject",
        "--force",
        "--pip-args=--no-cache-dir",
        "empty-project",
        f"real-pkg @ {project_ignoring_project_table.as_uri()}{marker}",
    ])

    injected = PipxMetadata(CTX.venvs / "empty-project").injected_packages["real-pkg"]
    assert (injected.package_version, injected.pip_args) == ("1.0", ["--no-cache-dir"])


@pytest.mark.parametrize("backend", [pytest.param("pip", id="pip"), pytest.param("uv", id="uv")])
@pytest.mark.usefixtures("pipx_temp_env")
def test_force_inject_named_reference_checks_declared_distribution(
    empty_project_wheel: Path, project_ignoring_project_table: Path, backend: str
) -> None:
    assert not run_pipx_cli(["install", "--backend", backend, str(empty_project_wheel)])

    assert run_pipx_cli([
        "inject",
        "--force",
        "empty-project",
        f"declared-name @ {project_ignoring_project_table.as_uri()}",
    ])

    assert not PipxMetadata(CTX.venvs / "empty-project").injected_packages


@pytest.mark.usefixtures("pipx_temp_env")
def test_inject_include_resources_from_dependency(
    local_extras_wheel: Path,
    empty_project_wheel: Path,
) -> None:
    assert not run_pipx_cli(["install", str(empty_project_wheel)])

    assert not run_pipx_cli([
        "inject",
        "empty-project",
        f"{local_extras_wheel}[tools]",
        "--include-resources-from",
        "PyCowsay",
    ])

    metadata: Final[PackageInfo] = PipxMetadata(CTX.venvs / "empty-project").injected_packages["repeatme"]
    assert (
        metadata.exposure.include_apps,
        metadata.exposure.include_resources_from,
        (CTX.bin_dir / app_name("repeatme")).exists(),
        (CTX.bin_dir / app_name("pycowsay")).exists(),
        (CTX.bin_dir / app_name("black")).exists(),
    ) == (True, ["pycowsay"], True, True, False)


@pytest.mark.usefixtures("pipx_temp_env")
def test_inject_main_package_preserves_included_dependency(
    local_extras_wheel: Path,
) -> None:
    assert not run_pipx_cli(["install", f"{local_extras_wheel}[tools]", "--include-resources-from", "pycowsay"])

    assert not run_pipx_cli(["inject", "repeatme", f"{local_extras_wheel}[cow]"])

    assert PipxMetadata(CTX.venvs / "repeatme").main_package.exposure.include_resources_from == ["pycowsay"]


@pytest.mark.usefixtures("pipx_temp_env")
def test_inject_force_replaces_included_dependency_resources(
    local_extras_wheel: Path,
    empty_project_wheel: Path,
) -> None:
    package: Final[str] = f"{local_extras_wheel}[tools]"
    assert not run_pipx_cli(["install", str(empty_project_wheel)])
    assert not run_pipx_cli(["inject", "empty-project", package, "--include-resources-from", "pycowsay"])

    assert not run_pipx_cli(["inject", "empty-project", package, "--force", "--include-resources-from", "black"])

    metadata: Final[PackageInfo] = PipxMetadata(CTX.venvs / "empty-project").injected_packages["repeatme"]
    assert (
        metadata.exposure.include_resources_from,
        (CTX.bin_dir / app_name("pycowsay")).exists(),
        (CTX.man_dir / "man6" / "pycowsay.6").exists(),
        (CTX.bin_dir / app_name("black")).exists(),
    ) == (["black"], False, False, True)


@pytest.mark.usefixtures("pipx_temp_env")
def test_inject_include_resources_from_missing_dependency_rolls_back(
    local_extras_wheel: Path,
    empty_project_wheel: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    assert not run_pipx_cli(["install", str(empty_project_wheel)])
    capsys.readouterr()

    assert run_pipx_cli(["inject", "empty-project", f"{local_extras_wheel}[cow]", "--include-resources-from", "black"])

    error: Final[str] = " ".join(capsys.readouterr().err.split())
    assert (
        "Cannot expose resources from black for package repeatme. "
        "Dependencies with apps, manual pages, or shell completions: pycowsay." in error,
        bool(run_pipx_cli(["runpip", "empty-project", "show", "repeatme"])),
        PipxMetadata(CTX.venvs / "empty-project").injected_packages,
    ) == (True, True, {})


@pytest.mark.parametrize(
    "requirements",
    [
        pytest.param("", id="no-apps"),
        pytest.param("Requires-Dist: pycowsay==0.0.0.2\n", id="apps-only-in-dependencies"),
    ],
)
@pytest.mark.usefixtures("pipx_temp_env")
def test_inject_include_apps_without_apps_rolls_back(
    make_wheel: Callable[[dict[str, str]], Path], empty_project_wheel: Path, requirements: str
) -> None:
    library: Final[Path] = make_wheel({
        "foo_bar_x.py": "",
        "foo_bar_x-1.dist-info/METADATA": f"Metadata-Version: 2.1\nName: foo-bar-x\nVersion: 1\n{requirements}",
        "foo_bar_x-1.dist-info/WHEEL": "Wheel-Version: 1.0\nRoot-Is-Purelib: true\nTag: py3-none-any\n",
        "foo_bar_x-1.dist-info/RECORD": "",
    })
    assert not run_pipx_cli(["install", str(empty_project_wheel)])

    assert run_pipx_cli(["inject", "empty-project", str(library), "--include-apps"])

    assert (
        run_pipx_cli(["runpip", "empty-project", "show", "foo-bar-x"]),
        PipxMetadata(CTX.venvs / "empty-project").injected_packages,
    ) == (1, {})


@pytest.mark.parametrize(
    "with_packages",
    [
        pytest.param((), id="no-extra-packages"),
        pytest.param(("black",), id="duplicate-from-requirements-file"),
        pytest.param(("pbr",), id="additional-package"),
    ],
)
@pytest.mark.usefixtures("pipx_temp_env")
def test_inject_with_req_file(
    capsys: pytest.CaptureFixture[str],
    caplog: pytest.LogCaptureFixture,
    tmp_path: Path,
    with_packages: tuple[str, ...],
) -> None:
    caplog.set_level(logging.INFO)

    req_file: Final[Path] = tmp_path / "inject-requirements.txt"
    req_file.write_text(
        textwrap.dedent(
            f"""
                {PKG["black"]["spec"]} # a comment inline
                {PKG["nox"]["spec"]}

                {PKG["isort"]["spec"]}
                # comment on separate line
            """
        ).strip()
    )
    assert not run_pipx_cli(["install", "pycowsay"])

    assert not run_pipx_cli([
        "inject",
        "pycowsay",
        *(PKG[pkg]["spec"] for pkg in with_packages),
        "--requirement",
        str(req_file),
    ])

    packages: Final[list[tuple[str, str]]] = sorted({
        (pkg, PKG[pkg]["spec"]) for pkg in ("black", "nox", "isort", *with_packages)
    })
    assert (
        f"Injecting packages: {[spec for _, spec in packages]!r}" in caplog.text,
        set(_INJECTED_PACKAGE_PATTERN.findall(capsys.readouterr().out)),
    ) == (True, {pkg for pkg, _ in packages})


@pytest.mark.usefixtures("installed_pycowsay")
def test_inject_req_file_with_byte_order_mark(tmp_path: Path) -> None:
    (req_file := tmp_path / "inject-requirements.txt").write_text(f"{PKG['black']['spec']}\n", encoding="utf-8-sig")

    assert not run_pipx_cli(["inject", "pycowsay", "--requirement", str(req_file)])

    assert list(PipxMetadata(CTX.venvs / "pycowsay").injected_packages) == ["black"]


@pytest.mark.usefixtures("installed_pycowsay")
@pytest.mark.parametrize(
    ("encoding", "prefix"),
    [
        pytest.param("utf-16", "", id="utf-16"),
        pytest.param("utf-16-le", "\ufeff", id="utf-16-le-bom"),
        pytest.param("utf-16-be", "\ufeff", id="utf-16-be-bom"),
    ],
)
def test_inject_req_file_with_utf16_byte_order_mark(tmp_path: Path, encoding: str, prefix: str) -> None:
    (req_file := tmp_path / "inject-requirements.txt").write_text(
        f"{prefix}{PKG['black']['spec']}\n", encoding=encoding, newline=""
    )

    assert not run_pipx_cli(["inject", "pycowsay", "--requirement", str(req_file)])

    assert list(PipxMetadata(CTX.venvs / "pycowsay").injected_packages) == ["black"]


@pytest.mark.parametrize(
    "create",
    [
        pytest.param(lambda _: None, id="missing"),
        pytest.param(Path.mkdir, id="directory"),
        pytest.param(lambda path: path.write_bytes(b"\xe9\n"), id="not-utf-8"),
    ],
)
@pytest.mark.usefixtures("installed_pycowsay")
def test_inject_reports_unreadable_req_file(
    tmp_path: Path, capsys: pytest.CaptureFixture[str], create: Callable[[Path], None]
) -> None:
    create(req_file := tmp_path / "inject-requirements.txt")

    assert run_pipx_cli(["inject", "pycowsay", "--requirement", str(req_file)])

    assert "Cannot read requirements file" in capsys.readouterr().err


def test_inject_bad_requirements_leaves_packages_unchanged(
    installed_pycowsay: Path, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    (valid := tmp_path / "valid.txt").write_text(f"{PKG['black']['spec']}\n", encoding="utf-8")
    (invalid := tmp_path / "truncated requirements file.txt").write_bytes(b"\xef\xbb")
    capsys.readouterr()

    assert (
        run_pipx_cli([
            "inject",
            installed_pycowsay.name,
            "--output",
            "json",
            "--requirement",
            str(valid),
            "--requirement",
            str(invalid),
        ])
        == 1
    )

    captured = capsys.readouterr()
    result = json.loads(captured.out)
    assert (
        result["command"],
        result["status"],
        result["errors"][0]["code"],
        result["errors"][0]["message"].startswith(f"Cannot read requirements file {invalid}:"),
        captured.err,
        PipxMetadata(installed_pycowsay).injected_packages,
    ) == (["inject"], "error", "pipx_error", True, "", {})


@pytest.mark.usefixtures("installed_pycowsay")
def test_force_inject_keeps_injected_pin() -> None:
    assert not run_pipx_cli(["inject", "pycowsay", PKG["black"]["spec"]])
    assert not run_pipx_cli(["pin", "pycowsay", "--injected-only"])

    assert not run_pipx_cli(["inject", "pycowsay", PKG["black"]["spec"], "--force"])

    assert PipxMetadata(CTX.venvs / "pycowsay").injected_packages["black"].pinned


@pytest.mark.parametrize(
    "replacement_spec",
    [pytest.param("{wheel}", id="declared-name"), pytest.param("my-plugin==2.0", id="normalized-name")],
)
@pytest.mark.usefixtures("pipx_temp_env")
def test_force_inject_keeps_pin_and_applies_current_exposure(tmp_path: Path, replacement_spec: str) -> None:
    pip_args: Final[str] = f"--pip-args=--no-index --find-links={tmp_path}"
    write_wheel(tmp_path, "plugin_helper", "1.0")
    wheel: Final[Path] = write_wheel(tmp_path, "My_Plugin", "1.0", requires=("plugin-helper",))
    assert not run_pipx_cli(["install", "--backend", "pip", str(write_wheel(tmp_path, "mytool", "1.0"))])
    assert not run_pipx_cli(["inject", "mytool", "--include-resources-from", "plugin-helper", str(wheel), pip_args])
    assert not run_pipx_cli(["pin", "mytool", "--injected-only"])
    launchers: Final[list[Path]] = [CTX.bin_dir / app_name(name) for name in ("My_Plugin", "plugin_helper")]
    assert all(path.exists() for path in launchers)
    replacement: Final[Path] = write_wheel(tmp_path, "My_Plugin", "2.0")

    assert not run_pipx_cli([
        "inject",
        "mytool",
        replacement_spec.format(wheel=replacement),
        "--force",
        pip_args,
    ])

    packages: Final[dict[str, PackageInfo]] = PipxMetadata(CTX.venvs / "mytool").injected_packages
    assert (
        {
            name: (package.pinned, package.package_version, package.exposure.include_apps)
            for name, package in packages.items()
        },
        [(path.exists(), path.is_symlink()) for path in launchers],
    ) == ({"My_Plugin": (True, "2.0", False)}, [(False, False), (False, False)])


@pytest.mark.usefixtures("pipx_temp_env")
def test_upgrade_keeps_pin_when_legacy_injections_have_two_spellings(tmp_path: Path) -> None:
    wheel: Final[Path] = write_wheel(tmp_path, "My_Plugin", "1.0")
    assert not run_pipx_cli(["install", "--backend", "pip", str(write_wheel(tmp_path, "mytool", "1.0"))])
    assert not run_pipx_cli(["inject", "mytool", str(wheel)])
    assert not run_pipx_cli(["pin", "mytool", "--injected-only"])
    venv_dir: Final[Path] = CTX.venvs / "mytool"
    metadata: Final[PipxMetadata] = PipxMetadata(venv_dir)
    metadata.injected_packages["my-plugin"] = replace(
        metadata.injected_packages["My_Plugin"], package="my-plugin", package_or_url="my-plugin==1.0", pinned=False
    )
    metadata.write()
    write_wheel(tmp_path, "My_Plugin", "2.0")

    assert not run_pipx_cli([
        "upgrade",
        "mytool",
        "--include-injected",
        f"--pip-args=--no-index --find-links={tmp_path}",
    ])

    assert {
        name: (package.pinned, package.package_version)
        for name, package in PipxMetadata(venv_dir).injected_packages.items()
    } == {"My_Plugin": (True, "1.0"), "my-plugin": (True, "1.0")}


@pytest.mark.usefixtures("pipx_temp_env")
def test_force_inject_reinstalls_without_storing_force(caplog: pytest.LogCaptureFixture) -> None:
    assert not run_pipx_cli(["install", "pycowsay"])
    assert not run_pipx_cli(["inject", "pycowsay", PKG["black"]["spec"], "--pip-args=--no-cache-dir"])

    caplog.clear()
    assert not run_pipx_cli([
        "inject",
        "pycowsay",
        PKG["black"]["spec"],
        "--force",
        "--verbose",
        "--pip-args=--no-cache-dir",
    ])

    assert (
        "--force-reinstall" in caplog.text,
        PipxMetadata(CTX.venvs / "pycowsay").injected_packages["black"].pip_args,
    ) == (True, ["--no-cache-dir"])


@pytest.mark.parametrize(
    ("backend", "inject_flags"),
    [
        pytest.param("pip", [["--force"]], id="pip-first-inject"),
        pytest.param("pip", [[], ["--force"]], id="pip-reinject"),
        pytest.param("uv", [[], ["--force"]], id="uv-reinject"),
    ],
)
@pytest.mark.usefixtures("pipx_temp_env")
def test_force_inject_keeps_main_package_a_plugin_depends_on(
    tmp_path: Path, backend: str, inject_flags: list[list[str]]
) -> None:
    plugin_index: Final[Path] = tmp_path / "plugin-index"
    write_wheel(plugin_index, "plugin", "1.0", requires=("tool",))
    write_wheel(plugin_index, "tool", "99.0")
    assert not run_pipx_cli(["install", "--backend", backend, str(write_wheel(tmp_path / "local", "tool", "1.0"))])
    inject: Final[list[str]] = ["inject", "tool", "plugin", f"--pip-args=--no-index --find-links={plugin_index}"]

    assert not any(run_pipx_cli([*inject, *flags]) for flags in inject_flags)

    assert module_version("tool") == "1.0"


@pytest.mark.parametrize("backend", ["pip", "uv"])
@pytest.mark.usefixtures("pipx_temp_env")
def test_multi_inject_accepts_named_source_only_packages(tmp_path: Path, backend: str) -> None:
    write_wheel(tmp_path, "peer", "1")
    assert not run_pipx_cli(["install", "--backend", backend, str(write_wheel(tmp_path, "tool", "1"))])

    assert not run_pipx_cli([
        "inject",
        "tool",
        "peer==1",
        PKG["shell-functools"]["spec"],
        f"--pip-args=--find-links='{tmp_path}' --no-binary=shell-functools",
    ])

    venv = Venv(CTX.venvs / "tool")
    assert {name: record.package_version for name, record in venv.pipx_metadata.injected_packages.items()} == {
        "peer": "1",
        "shell-functools": "0.3.0",
    }


@pytest.mark.parametrize("backend", ["pip", "uv"])
@pytest.mark.usefixtures("pipx_temp_env")
def test_multi_inject_reuses_a_skipped_named_operand_with_a_source_only_package(tmp_path: Path, backend: str) -> None:
    write_wheel(tmp_path, "peer", "1")
    write_wheel(tmp_path, "peer", "2")
    write_wheel(tmp_path, "bundle", "1", requires=("peer",))
    assert not run_pipx_cli(["install", "--backend", backend, str(write_wheel(tmp_path, "tool", "1"))])
    options = f"--pip-args=--find-links='{tmp_path}' --no-binary=shell-functools"
    assert not run_pipx_cli(["inject", "tool", "peer==1", options])
    record = next(Venv(CTX.venvs / "tool").site_packages[0].glob("peer-*.dist-info/RECORD"))
    prior = (record.read_bytes(), record.stat().st_ino)

    assert not run_pipx_cli(["inject", "tool", "bundle", "peer", PKG["shell-functools"]["spec"], options])

    assert (record.read_bytes(), record.stat().st_ino) == prior
    packages = Venv(CTX.venvs / "tool").pipx_metadata.injected_packages
    assert {name: package.package_version for name, package in packages.items()} == {
        "bundle": "1",
        "peer": "1",
        "shell-functools": "0.3.0",
    }


@pytest.mark.parametrize("backend", ["pip", "uv"])
@pytest.mark.usefixtures("pipx_temp_env")
def test_multi_inject_rolls_back_only_the_operand_with_a_provenance_failure(
    tmp_path: Path, backend: str, mocker: MockerFixture, capsys: pytest.CaptureFixture[str]
) -> None:
    write_wheel(tmp_path, "alpha", "1", requires=("gamma",))
    write_wheel(tmp_path, "gamma", "1")
    beta = write_wheel(tmp_path, "beta", "1", requires=("alpha",))
    assert not run_pipx_cli(["install", "--backend", backend, str(write_wheel(tmp_path, "tool", "1"))])
    replace_file = Path.replace

    def refuse_beta_record(source: Path, target: str | Path) -> Path:
        path = Path(target)
        if path.name == "RECORD" and path.parent.name == "beta-1.dist-info":
            raise PermissionError(path)
        return replace_file(source, target)

    mocker.patch.object(Path, "replace", autospec=True, side_effect=refuse_beta_record)
    capsys.readouterr()
    assert run_pipx_cli([
        "inject",
        "--output",
        "json",
        "tool",
        "--include-apps",
        "alpha",
        f"beta @ {beta.as_uri()}",
        "gamma",
        f"--pip-args=--find-links='{tmp_path}'",
    ])

    assert (
        json.loads(capsys.readouterr().out)["errors"][0]["message"]
        == "Cannot restore the original package source for beta."
    )
    venv = Venv(CTX.venvs / "tool")
    assert (
        set(venv.pipx_metadata.injected_packages),
        venv.has_package("beta"),
        venv.has_package("gamma"),
        (CTX.bin_dir / app_name("alpha")).exists(),
        (CTX.bin_dir / app_name("beta")).exists(),
        list(venv.site_packages[0].glob("alpha-*.dist-info/direct_url.json")),
        list(venv.site_packages[0].glob("gamma-*.dist-info/direct_url.json")),
    ) == ({"alpha"}, False, True, True, False, [], [])


@pytest.mark.parametrize("backend", ["pip", "uv"])
@pytest.mark.usefixtures("pipx_temp_env")
def test_multi_inject_consumes_a_previously_normalized_named_package(tmp_path: Path, backend: str) -> None:
    write_wheel(tmp_path, "alpha", "1")
    beta = write_wheel(tmp_path, "beta", "1", requires=("alpha",))
    assert not run_pipx_cli(["install", "--backend", backend, str(write_wheel(tmp_path, "tool", "1"))])

    assert not run_pipx_cli([
        "inject",
        "tool",
        "alpha",
        f"beta @ {beta.as_uri()}",
        f"--pip-args=--find-links='{tmp_path}'",
    ])

    venv = Venv(CTX.venvs / "tool")
    assert set(venv.pipx_metadata.injected_packages) == {"alpha", "beta"}
    assert not list(venv.site_packages[0].glob("alpha-*.dist-info/direct_url.json"))


@pytest.mark.parametrize("backend", ["pip", "uv"])
@pytest.mark.parametrize(
    "reference", [pytest.param("plugin @ {uri}", id="named-wheel"), pytest.param("{uri}", id="wheel-url")]
)
@pytest.mark.usefixtures("pipx_temp_env")
def test_multi_inject_uses_the_explicit_source_for_an_earlier_dependency(
    tmp_path: Path, backend: str, reference: str
) -> None:
    tool: Final[Path] = write_wheel(tmp_path, "tool", "1")
    write_wheel(tmp_path, "bundle", "1", requires=("plugin",))
    write_wheel(tmp_path, "plugin", "1", requires=("index-helper",))
    write_wheel(tmp_path, "index_helper", "1")
    write_wheel(tmp_path, "helper", "1")
    plugin: Final[Path] = write_wheel(tmp_path / "plugins", "plugin", "1", requires=("helper",))
    assert not run_pipx_cli(["install", "--backend", backend, str(tool)])

    assert not run_pipx_cli([
        "inject",
        "tool",
        "bundle",
        reference.format(uri=plugin.as_uri()),
        f"--pip-args=--find-links='{tmp_path}'",
    ])

    venv: Final[Venv] = Venv(CTX.venvs / "tool")
    actual = venv.get_venv_metadata_for_package("plugin", set())
    assert (
        set(venv.pipx_metadata.injected_packages),
        set(actual.resources.app_paths_of_dependencies),
        venv.has_package("index-helper"),
    ) == ({"bundle", "plugin"}, {"helper"}, False)


@pytest.mark.parametrize("backend", ["pip", "uv"])
@pytest.mark.usefixtures("pipx_temp_env")
def test_multi_inject_binds_sources_past_an_invalid_operand(tmp_path: Path, backend: str) -> None:
    tool: Final[Path] = write_wheel(tmp_path, "tool", "1")
    write_wheel(tmp_path, "bundle", "1", requires=("plugin",))
    plugin: Final[Path] = write_wheel(tmp_path / "plugins", "plugin", "1")
    assert not run_pipx_cli(["install", "--backend", backend, str(tool)])

    assert run_pipx_cli([
        "inject",
        "tool",
        "bundle",
        "invalid!",
        f"plugin @ {plugin.as_uri()}",
        f"--pip-args=--find-links='{tmp_path}'",
    ])

    venv: Final[Venv] = Venv(CTX.venvs / "tool")
    assert (set(venv.pipx_metadata.injected_packages), venv.has_package("plugin")) == ({"bundle"}, True)


@pytest.mark.parametrize("backend", ["pip", "uv"])
@pytest.mark.parametrize("initial_spec", [pytest.param("{path}", id="direct"), pytest.param("plugin==1", id="named")])
@pytest.mark.usefixtures("pipx_temp_env")
def test_multi_inject_preserves_the_source_of_an_already_recorded_package(
    tmp_path: Path, backend: str, initial_spec: str
) -> None:
    tool: Final[Path] = write_wheel(tmp_path, "tool", "1")
    plugin: Final[Path] = write_wheel(tmp_path / "plugins", "plugin", "1")
    alternate: Final[Path] = write_wheel(tmp_path, "plugin", "2")
    bundle: Final[Path] = write_wheel(tmp_path, "bundle", "1", requires=("plugin",))
    assert not run_pipx_cli(["install", "--backend", backend, str(tool)])
    source = initial_spec.format(path=plugin)
    assert not run_pipx_cli(["inject", "tool", source, f"--pip-args=--find-links='{plugin.parent}'"])
    record = next(Venv(CTX.venvs / "tool").site_packages[0].glob("plugin-*.dist-info/RECORD"))
    previous = (record.read_bytes(), record.stat().st_ino)

    assert not run_pipx_cli(["inject", "tool", str(bundle), f"plugin @ {alternate.as_uri()}"])

    assert Venv(CTX.venvs / "tool").pipx_metadata.injected_packages["plugin"].package_or_url == source
    assert (record.read_bytes(), record.stat().st_ino) == previous


@pytest.mark.parametrize("backend", ["pip", "uv"])
@pytest.mark.usefixtures("pipx_temp_env")
def test_multi_inject_rolls_back_if_a_skipped_package_cannot_satisfy_a_dependency(tmp_path: Path, backend: str) -> None:
    tool: Final[Path] = write_wheel(tmp_path, "tool", "1")
    write_wheel(tmp_path, "plugin", "1")
    bundle: Final[Path] = write_wheel(tmp_path, "bundle", "1", requires=("plugin>=2",))
    assert not run_pipx_cli(["install", "--backend", backend, str(tool)])
    assert not run_pipx_cli(["inject", "tool", "plugin", f"--pip-args=--find-links='{tmp_path}'"])

    assert run_pipx_cli(["inject", "tool", str(bundle), "plugin"])

    venv: Final[Venv] = Venv(CTX.venvs / "tool")
    assert (venv.has_package("bundle"), venv.pipx_metadata.injected_packages["plugin"].package_version) == (False, "1")


@pytest.mark.usefixtures("pipx_temp_env")
def test_multi_inject_skips_already_installed_dependencies_without_source_records(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    write_wheel(tmp_path, "left", "1")
    write_wheel(tmp_path, "right", "1")
    tool: Final[Path] = write_wheel(tmp_path, "tool", "1", requires=("left", "right"))
    assert not run_pipx_cli(["install", str(tool), f"--pip-args=--find-links='{tmp_path}'"])
    capsys.readouterr()

    assert not run_pipx_cli(["inject", "--output", "json", "tool", "left", "right"])

    assert [entry["package"] for entry in json.loads(capsys.readouterr().out)["data"]["skipped"]] == ["left", "right"]


@pytest.mark.usefixtures("pipx_temp_env")
def test_multi_inject_refuses_unrecorded_installed_operand(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    write_wheel(tmp_path, "helper", "1")
    tool: Final[Path] = write_wheel(tmp_path, "tool", "1", requires=("helper",))
    assert not run_pipx_cli(["install", str(tool), f"--pip-args=--find-links='{tmp_path}'"])
    bundle: Final[Path] = write_wheel(tmp_path, "bundle", "1")

    assert run_pipx_cli(["inject", "tool", str(bundle), "helper"])

    assert (
        "alreadyinstalledwithoutarecordedsource" in "".join(capsys.readouterr().err.split()),
        Venv(CTX.venvs / "tool").has_package("bundle"),
    ) == (True, False)


@pytest.mark.usefixtures("pipx_temp_env")
def test_multi_inject_refuses_conflicting_sources_before_install(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    tool: Final[Path] = write_wheel(tmp_path, "tool", "1")
    first: Final[Path] = write_wheel(tmp_path / "one", "plugin", "1")
    second: Final[Path] = write_wheel(tmp_path / "two", "plugin", "1")
    assert not run_pipx_cli(["install", str(tool)])

    assert run_pipx_cli(["inject", "tool", str(first), str(second)])

    assert (
        "multiplesourcesorversionsofplugin" in "".join(capsys.readouterr().err.split()),
        Venv(CTX.venvs / "tool").has_package("plugin"),
    ) == (True, False)


@pytest.mark.parametrize(
    "spec", [pytest.param("{project}", id="project"), pytest.param("{uri}/distribution.tar.gz", id="archive-url")]
)
@pytest.mark.usefixtures("installed_pycowsay")
def test_multi_inject_requires_a_name_for_an_opaque_source(
    project_ignoring_project_table: Path, capsys: pytest.CaptureFixture[str], spec: str
) -> None:
    source = spec.format(project=project_ignoring_project_table, uri=project_ignoring_project_table.as_uri())
    assert run_pipx_cli(["inject", "--output", "json", "pycowsay", source, "black"])

    error = json.loads(capsys.readouterr().out)["errors"][0]
    assert (error["package"], "use 'name @ URL'" in error["message"]) == (source, True)


@pytest.mark.parametrize("backend", ["pip", "uv"])
@pytest.mark.usefixtures("pipx_temp_env")
def test_inject_replays_editable_project(empty_project: Path, backend: str) -> None:
    assert not run_pipx_cli(["install", "--backend", backend, "pycowsay"])
    assert not run_pipx_cli(["inject", "--editable", "pycowsay", str(empty_project)])

    assert not run_pipx_cli(["reinstall", "pycowsay"])

    venv: Final[Venv] = Venv(CTX.venvs / "pycowsay")
    record: Final[Path] = next(venv.site_packages[0].glob("empty_project-*.dist-info/direct_url.json"))
    assert json.loads(record.read_text(encoding="utf-8")) == {
        "url": empty_project.as_uri(),
        "dir_info": {"editable": True},
    }


@pytest.mark.usefixtures("installed_pycowsay")
def test_inject_refuses_an_unknown_managed_version(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    venv_dir: Final[Path] = CTX.venvs / "pycowsay"
    metadata: Final[PipxMetadata] = PipxMetadata(venv_dir)
    metadata.main_package = replace(metadata.main_package, package_version=None)
    metadata.write()

    assert run_pipx_cli(["inject", "pycowsay", str(write_wheel(tmp_path, "plugin", "1.0"))])

    assert (
        "Cannot constrain a package without a valid name and installed version"
        in " ".join(capsys.readouterr().err.split()),
        Venv(venv_dir).has_package("plugin"),
    ) == (True, False)


@pytest.mark.usefixtures("installed_pycowsay")
def test_inject_rolls_back_a_missing_dependency(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    plugin: Final[Path] = write_wheel(tmp_path, "plugin", "1.0", requires=("helper",))

    assert run_pipx_cli(["inject", "pycowsay", str(plugin), "--pip-args=--no-deps"])

    assert (
        "cannot find package 'helper' metadata" in " ".join(capsys.readouterr().err.split()),
        Venv(CTX.venvs / "pycowsay").has_package("plugin"),
    ) == (True, False)


@pytest.mark.usefixtures("pipx_temp_env")
def test_inject_leaves_a_shared_dependency_compatible(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    write_wheel(tmp_path, "helper", "1.0")
    write_wheel(tmp_path, "helper", "2.0")
    tool: Final[Path] = write_wheel(tmp_path, "tool", "1.0", requires=("helper==1",))
    plugin: Final[Path] = write_wheel(tmp_path, "plugin", "1.0", requires=("helper==2",))
    pip_args: Final[str] = f"--pip-args=--find-links='{tmp_path}'"
    assert not run_pipx_cli(["install", "--backend", "pip", str(tool), pip_args])

    assert run_pipx_cli(["inject", "tool", str(plugin), pip_args])

    venv: Final[Venv] = Venv(CTX.venvs / "tool")
    assert (
        "it requires helper==1" in capsys.readouterr().err,
        venv.get_venv_metadata_for_package("helper", set()).package_version,
        venv.has_package("plugin"),
    ) == (True, "1.0", False)


@pytest.mark.usefixtures("pipx_temp_env")
def test_inject_keeps_a_package_linked_into_another_environment(
    tmp_path: Path, before_venv_subprocess: Callable[[Path, Callable[[], None]], None]
) -> None:
    assert not run_pipx_cli(["install", "--backend", "uv", "pycowsay"])
    metadata: Final[Path] = next((CTX.venvs / "pycowsay").rglob("pycowsay-*.dist-info/METADATA"))
    plugin: Final[Path] = write_wheel(tmp_path, "plugin", "1.0")
    linked: Final[Path] = tmp_path / "METADATA"
    before_venv_subprocess(plugin, lambda: linked.hardlink_to(metadata))

    assert not run_pipx_cli(["inject", "pycowsay", str(plugin)])

    assert linked.samefile(metadata)
    assert Venv(CTX.venvs / "pycowsay").has_package("plugin")


@pytest.mark.usefixtures("pipx_temp_env")
def test_inject_rolls_back_a_dependency_wide_reinstall(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    tool: Final[Path] = write_wheel(tmp_path, "tool", "1.0")
    plugin: Final[Path] = write_wheel(tmp_path, "plugin", "1.0", requires=("tool",))
    assert not run_pipx_cli(["install", "--backend", "pip", str(tool)])

    assert run_pipx_cli([
        "inject",
        "tool",
        str(plugin),
        f"--pip-args=--force-reinstall --no-index --find-links='{tmp_path}'",
    ])

    venv: Final[Venv] = Venv(CTX.venvs / "tool")
    assert (
        "replaced another managed package" in capsys.readouterr().err,
        venv.has_package("plugin"),
        venv.pipx_metadata.main_package.package_or_url,
    ) == (True, False, str(tool))


@pytest.mark.usefixtures("pipx_temp_env")
def test_inject_inherits_cooldown(
    package_cache_dir: Path,
    empty_project_wheel: Path,
    caplog: pytest.LogCaptureFixture,
) -> None:
    pip_args: Final[str] = f"--pip-args=--no-index --find-links={package_cache_dir}"
    assert not run_pipx_cli(["install", "--cooldown", "7", pip_args, PKG["pycowsay"]["spec"]])
    caplog.clear()

    assert not run_pipx_cli(["inject", "pycowsay", pip_args, str(empty_project_wheel)])

    metadata: Final[PipxMetadata] = PipxMetadata(CTX.venvs / "pycowsay")
    assert (
        "--uploaded-prior-to P7D" in caplog.text,
        metadata.injected_packages["empty-project"].cooldown_days,
    ) == (True, 7)


@pytest.mark.usefixtures("pipx_temp_env")
def test_force_inject_reuses_injected_package_cooldown(
    package_cache_dir: Path,
    empty_project_wheel: Path,
    caplog: pytest.LogCaptureFixture,
) -> None:
    pip_args: Final[str] = f"--pip-args=--no-index --find-links={package_cache_dir}"
    assert not run_pipx_cli(["install", pip_args, PKG["pycowsay"]["spec"]])
    assert not run_pipx_cli(["inject", "--cooldown", "7", "pycowsay", pip_args, str(empty_project_wheel)])
    caplog.clear()

    assert not run_pipx_cli(["inject", "--force", "pycowsay", pip_args, str(empty_project_wheel)])

    assert (
        "--uploaded-prior-to P7D" in caplog.text,
        PipxMetadata(CTX.venvs / "pycowsay").injected_packages["empty-project"].cooldown_days,
    ) == (True, 7)


_CREDENTIALED_SPEC: Final[str] = "plugin @ http://u:s3cr3ttok@127.0.0.1:9/plugin-1.0-py3-none-any.whl"


@pytest.mark.usefixtures("pipx_temp_env")
def test_inject_json_reports_missing_environment_on_one_line(capsys: pytest.CaptureFixture[str]) -> None:
    assert run_pipx_cli(["inject", "--output", "json", "missing-venv", "black"])

    assert json.loads(capsys.readouterr().out)["errors"][0]["message"] == (
        "Can't inject 'black' into nonexistent Virtual Environment 'missing-venv'. Be sure to install the package "
        "first with 'pipx install missing-venv' before injecting into it."
    )


@pytest.mark.usefixtures("pipx_temp_env")
@pytest.mark.parametrize(
    "backend",
    [
        pytest.param("pip", id="pip"),
        pytest.param(
            "uv", id="uv", marks=pytest.mark.skipif(shutil.which("uv") is None, reason="uv binary not on PATH")
        ),
    ],
)
def test_inject_json_failure_carries_the_installer_error(
    make_project_with_dependency: Callable[[str], Path],
    capsys: pytest.CaptureFixture[str],
    backend: str,
) -> None:
    assert not run_pipx_cli(["install", "--backend", backend, "pycowsay"])
    project: Final[Path] = make_project_with_dependency("no-such-dependency-for-pipx")
    capsys.readouterr()

    assert run_pipx_cli(["inject", "--output", "json", "pycowsay", str(project)])

    assert "no-such-dependency-for-pipx" in json.loads(capsys.readouterr().out)["errors"][0]["message"]


@pytest.mark.usefixtures("pipx_temp_env")
def test_inject_logs_packages_without_url_credentials(caplog: pytest.LogCaptureFixture) -> None:
    run_pipx_cli(["inject", "missing-venv", _CREDENTIALED_SPEC])

    assert f"Injecting packages: {[redact_url_credentials(_CREDENTIALED_SPEC)]!r}" in caplog.text


@pytest.mark.usefixtures("pipx_temp_env")
def test_inject_json_failure_reports_package_without_url_credentials(capsys: pytest.CaptureFixture[str]) -> None:
    run_pipx_cli(["inject", "--output", "json", "missing-venv", _CREDENTIALED_SPEC])

    assert json.loads(capsys.readouterr().out)["errors"][0]["package"] == redact_url_credentials(_CREDENTIALED_SPEC)
