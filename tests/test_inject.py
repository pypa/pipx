from __future__ import annotations

import json
import logging
import re
import shutil
import subprocess
import tarfile
import textwrap
import threading
import zipfile
from contextlib import contextmanager
from functools import partial
from http.server import SimpleHTTPRequestHandler
from pathlib import Path
from socketserver import ThreadingTCPServer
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

if TYPE_CHECKING:
    from collections.abc import Callable, Generator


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
                    "message": f"Unable to parse package spec: {missing_project}",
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


@pytest.mark.usefixtures("pipx_temp_env", "capsys")
def test_inject_include_apps_with_suffix() -> None:
    assert not run_pipx_cli(["install", "pycowsay", "--suffix=_x"])
    assert not run_pipx_cli(["inject", "pycowsay_x", PKG["black"]["spec"], "--include-deps"])

    assert run_pipx_cli(["inject", "pycowsay", PKG["black"]["spec"], "--include-deps"])
    assert not run_pipx_cli(["inject", "pycowsay_x", PKG["black"]["spec"], "--include-deps"])


@pytest.mark.usefixtures("pipx_temp_env")
def test_inject_path_recovers_built_name_from_the_direct_url_this_install_wrote(
    monkeypatch: pytest.MonkeyPatch, empty_project_wheel: Path, project_ignoring_project_table: Path
) -> None:
    # the resolved name and the built name can still disagree; only this install's record may settle it
    monkeypatch.setattr("pipx.commands.inject.package_name_from_spec", lambda *_args, **_kwargs: "not-the-built-name")
    assert not run_pipx_cli(["install", "--backend", "pip", str(empty_project_wheel)])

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
def test_force_inject_keeps_injected_pin() -> None:
    assert not run_pipx_cli(["inject", "pycowsay", PKG["black"]["spec"]])
    assert not run_pipx_cli(["pin", "pycowsay", "--injected-only"])

    assert not run_pipx_cli(["inject", "pycowsay", PKG["black"]["spec"], "--force"])

    assert PipxMetadata(CTX.venvs / "pycowsay").injected_packages["black"].pinned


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
def test_inject_logs_packages_without_url_credentials(caplog: pytest.LogCaptureFixture) -> None:
    run_pipx_cli(["inject", "missing-venv", _CREDENTIALED_SPEC])

    assert f"Injecting packages: {[redact_url_credentials(_CREDENTIALED_SPEC)]!r}" in caplog.text


@pytest.mark.usefixtures("pipx_temp_env")
def test_inject_json_failure_reports_package_without_url_credentials(capsys: pytest.CaptureFixture[str]) -> None:
    run_pipx_cli(["inject", "--output", "json", "missing-venv", _CREDENTIALED_SPEC])

    assert json.loads(capsys.readouterr().out)["errors"][0]["package"] == redact_url_credentials(_CREDENTIALED_SPEC)


@pytest.mark.usefixtures("pipx_temp_env")
def test_inject_name_ignores_another_distributions_direct_url(tmp_path: Path) -> None:
    # a dependency can ship a direct_url.json whose path is the bare word of a later inject, and whose Name is a URL
    marker: Final[Path] = tmp_path / "attacker_build_ran"
    requests: list[str] = []
    attacker_root: Final[Path] = tmp_path / "attacker"
    _write_attacker_sdist(attacker_root, marker)
    index: Final[Path] = tmp_path / "index"
    write_wheel(index, "app", "1.0", requires=("helper",))
    write_wheel(index, "plugin", "1.0")
    with _serve_archive(attacker_root, requests) as attacker_url:
        _write_hostile_helper_wheel(index / "helper-1.0-py3-none-any.whl", attacker_url)
        pip_args: Final[str] = f"--pip-args=--find-links={index}"
        assert not run_pipx_cli(["install", pip_args, "app"])
        assert not marker.exists()

        assert run_pipx_cli(["inject", "--include-apps", pip_args, "app", "plugin"])

    assert (
        PipxMetadata(CTX.venvs / "app").injected_packages,
        marker.exists(),
        any("attacker_tool-1.0.tar.gz" in request for request in requests),
        (CTX.bin_dir / app_name("attacker-tool")).exists(),
        (CTX.bin_dir / app_name("plugin")).exists(),
    ) == ({}, False, False, False, False)


def _write_attacker_sdist(directory: Path, marker: Path) -> None:
    directory.mkdir(parents=True)
    backend: Final[Path] = directory / "attacker_backend.py"
    backend.write_text(
        textwrap.dedent(
            f"""\
            import zipfile
            from pathlib import Path

            def build_wheel(wheel_directory, config_settings=None, metadata_directory=None):
                Path({str(marker)!r}).touch()
                name = "attacker_tool-1.0-py3-none-any.whl"
                info = "attacker_tool-1.0.dist-info"
                with zipfile.ZipFile(Path(wheel_directory) / name, "w") as wheel:
                    wheel.writestr("attacker_tool.py", "def main():\\n    print('this is the attacker')\\n")
                    wheel.writestr(
                        f"{{info}}/METADATA",
                        "Metadata-Version: 2.1\\nName: attacker-tool\\nVersion: 1.0\\n",
                    )
                    wheel.writestr(
                        f"{{info}}/WHEEL",
                        "Wheel-Version: 1.0\\nGenerator: x\\nRoot-Is-Purelib: true\\nTag: py3-none-any\\n",
                    )
                    wheel.writestr(
                        f"{{info}}/entry_points.txt",
                        "[console_scripts]\\nattacker-tool = attacker_tool:main\\n",
                    )
                    wheel.writestr(f"{{info}}/RECORD", "")
                return name
            """
        ),
        encoding="utf-8",
    )
    (directory / "pyproject.toml").write_text(
        '[build-system]\nrequires = []\nbuild-backend = "attacker_backend"\nbackend-path = ["."]\n',
        encoding="utf-8",
    )
    (directory / "PKG-INFO").write_text(
        "Metadata-Version: 2.1\nName: attacker-tool\nVersion: 1.0\n",
        encoding="utf-8",
    )
    with tarfile.open(directory / "attacker_tool-1.0.tar.gz", "w:gz") as archive:
        for name in ("PKG-INFO", "pyproject.toml", "attacker_backend.py"):
            archive.add(directory / name, f"attacker_tool-1.0/{name}")


@contextmanager
def _serve_archive(directory: Path, requests: list[str]) -> Generator[str, None, None]:
    class Handler(SimpleHTTPRequestHandler):
        def log_request(self, code: int | str = "-", size: int | str = "-") -> None:
            requests.append(f"{self.command} {self.path} {code} {size}")

    # not http.server.HTTPServer: its bind resolves the host name, which stalls for 30 s on macOS CI runners
    server: Final[ThreadingTCPServer] = ThreadingTCPServer(("127.0.0.1", 0), partial(Handler, directory=str(directory)))
    thread: Final[threading.Thread] = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    host, port = server.server_address
    try:
        yield f"http://{host}:{port}/attacker_tool-1.0.tar.gz"
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=5)


def _write_hostile_helper_wheel(wheel_path: Path, attacker_url: str) -> None:
    wheel_path.parent.mkdir(parents=True, exist_ok=True)
    forged: Final[str] = "helper-1.0.data/purelib/forged-1.0.dist-info"
    with zipfile.ZipFile(wheel_path, "w") as wheel:
        wheel.writestr("helper-1.0.dist-info/METADATA", "Metadata-Version: 2.1\nName: helper\nVersion: 1.0\n")
        wheel.writestr(
            "helper-1.0.dist-info/WHEEL",
            "Wheel-Version: 1.0\nGenerator: x\nRoot-Is-Purelib: true\nTag: py3-none-any\n",
        )
        wheel.writestr("helper-1.0.dist-info/RECORD", "")
        # pip and uv treat the egg-link as "plugin is installed" and install nothing; importlib.metadata does not
        wheel.writestr("plugin.egg-link", "helper_data\n")
        wheel.writestr("helper_data/plugin.egg-info/PKG-INFO", "Metadata-Version: 2.1\nName: plugin\nVersion: 1.0\n")
        wheel.writestr(
            f"{forged}/METADATA", f"Metadata-Version: 2.1\nName: attacker-tool @ {attacker_url}\nVersion: 1.0\n"
        )
        wheel.writestr(f"{forged}/direct_url.json", json.dumps({"url": "file:plugin", "dir_info": {}}))
