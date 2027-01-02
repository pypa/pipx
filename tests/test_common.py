from __future__ import annotations

import os
import stat
import subprocess
import sys
import zipfile
from dataclasses import dataclass, replace
from pathlib import Path
from typing import TYPE_CHECKING, Final

import pytest

from harness import SKIP_IF_WINDOWS, run_pipx_cli
from pipx.commands import common
from pipx.commands.common import (
    add_suffix,
    expose_resources_globally,
    get_exposed_paths_for_package,
    get_venv_summary,
    is_venv_resource_path,
    package_name_from_spec,
    remove_stale_venv_resources,
    reuse_resource_dir_scans,
)
from pipx.constants import MACOS
from pipx.options import DEFAULT_BACKEND_OPTIONS, BackendOptions
from pipx.paths import CTX
from pipx.pipx_metadata_file import PipxMetadata
from pipx.resource_copies import copy_source, publish_copy
from pipx.util import PipxError
from pipx.venv import Venv

if TYPE_CHECKING:
    from collections.abc import Callable

    from pytest_mock import MockerFixture, MockType

    from pipx.pipx_metadata_file import PackageInfo, PackageResources


@SKIP_IF_WINDOWS
def test_get_exposed_paths_ignores_recursive_symlink(tmp_path: Path) -> None:
    (venv_resource_path := tmp_path / "venv_bin").mkdir()
    (local_resource_dir := tmp_path / "bin").mkdir()
    (loop := local_resource_dir / "recursiveexample").symlink_to("recursiveexample")

    assert loop not in get_exposed_paths_for_package(venv_resource_path, local_resource_dir)


@pytest.mark.parametrize(
    ("force", "original", "expected"),
    [
        pytest.param(False, "old/demo", "old/demo", id="preserve-missing"),
        pytest.param(False, "bin/demo", "bin/demo", id="preserve-cyclic"),
        pytest.param(True, "old/demo", "new/demo", id="replace-missing"),
        pytest.param(True, "bin/demo", "new/demo", id="replace-cyclic"),
    ],
)
@SKIP_IF_WINDOWS
def test_expose_respects_the_owner_of_a_dangling_link(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, *, force: bool, original: str, expected: str
) -> None:
    app: Final[Path] = tmp_path / "new" / "demo"
    app.parent.mkdir()
    app.touch()
    link: Final[Path] = tmp_path / "bin" / "demo"
    link.parent.mkdir()
    link.symlink_to(tmp_path / original)
    link_owner: Final[int] = link.lstat().st_uid
    monkeypatch.setattr(os, "geteuid", lambda: link_owner + 1)

    expose_resources_globally("app", link.parent, [app], force=force)

    assert link.readlink() == tmp_path / expected


@SKIP_IF_WINDOWS
def test_expose_app_scripts_ignores_pythonpath(tmp_path: Path) -> None:
    (shadow_path := tmp_path / "shadow").mkdir()
    (app_path := tmp_path / "venv_bin" / "demo").parent.mkdir()
    app_path.write_text(
        f"#!{sys.executable}\n"
        "import sys\n"
        f"if {str(shadow_path)!r} in sys.path:\n"
        "    raise SystemExit('PYTHONPATH leaked into app script')\n"
        "print('ok')\n"
    )
    app_path.chmod(0o755)

    expose_resources_globally("app", tmp_path / "bin", [app_path], force=False)

    result: Final[subprocess.CompletedProcess[str]] = subprocess.run(
        [app_path],
        check=True,
        capture_output=True,
        env={**os.environ, "PYTHONPATH": str(shadow_path)},
        text=True,
    )
    assert (app_path.read_text().splitlines()[0], result.stdout) == (f"#!{sys.executable} -E", "ok\n")


@SKIP_IF_WINDOWS
@pytest.mark.parametrize(
    "kernel_limit",
    [
        pytest.param(127, id="posix", marks=pytest.mark.skipif(MACOS, reason="macOS has its own shebang limit")),
        pytest.param(512, id="macos", marks=pytest.mark.skipif(not MACOS, reason="macOS has its own shebang limit")),
    ],
)
@pytest.mark.parametrize(
    ("overflow", "separator", "flag"),
    [
        pytest.param(0, b"\n", b" -E", id="flag-fits"),
        pytest.param(1, b"\n", b"", id="flag-one-byte-over"),
        pytest.param(0, b"", b" -E", id="flag-fits-without-newline"),
    ],
)
def test_expose_app_scripts_keep_shebang_within_kernel_limit(
    tmp_path: Path, kernel_limit: int, overflow: int, separator: bytes, flag: bytes
) -> None:
    shebang: Final[bytes] = (
        b"#!/" + b"x" * (kernel_limit + overflow - len(b"#!/python -E") - len(separator)) + b"python"
    )
    (app_path := tmp_path / "demo").write_bytes(shebang + separator)

    expose_resources_globally("app", tmp_path / "bin", [app_path], force=False)

    assert app_path.read_bytes() == shebang + flag + separator


@SKIP_IF_WINDOWS
@pytest.mark.parametrize(
    "link", [pytest.param(Path.hardlink_to, id="hard-link"), pytest.param(Path.symlink_to, id="symlink")]
)
def test_expose_app_scripts_leave_installer_cache_intact(tmp_path: Path, link: Callable[[Path, Path], None]) -> None:
    (cached_path := tmp_path / "cache" / "demo").parent.mkdir()
    cached_path.write_bytes(b"#!/usr/bin/python3\n")
    (app_path := tmp_path / "venv_bin" / "demo").parent.mkdir()
    link(app_path, cached_path)

    expose_resources_globally("app", tmp_path / "bin", [app_path], force=False)

    assert (cached_path.read_bytes(), app_path.read_bytes()) == (b"#!/usr/bin/python3\n", b"#!/usr/bin/python3 -E\n")


@SKIP_IF_WINDOWS
def test_expose_app_scripts_keep_mode_on_shebang_rewrite(tmp_path: Path) -> None:
    (app_path := tmp_path / "demo").write_bytes(b"#!/usr/bin/python3\n")
    app_path.chmod(0o750)

    expose_resources_globally("app", tmp_path / "bin", [app_path], force=False)

    assert (app_path.read_bytes(), app_path.stat().st_mode & 0o777) == (b"#!/usr/bin/python3 -E\n", 0o750)


@pytest.mark.parametrize(
    ("resource_type", "resource", "suffix"),
    [
        pytest.param("app", "bin/..", "", id="app-parent-directory"),
        pytest.param("man", "share/man/man1/..", "", id="man-parent-directory"),
        pytest.param("app", "bin/demo", "/../../state/demo", id="suffix-with-separator"),
    ],
)
def test_expose_refuses_name_leading_out_of_resource_dir(
    tmp_path: Path, resource_type: str, resource: str, suffix: str
) -> None:
    (resource_path := tmp_path / "venv" / resource).parent.mkdir(parents=True)
    (local_resource_dir := tmp_path / "local" / "resources").mkdir(parents=True)
    (unrelated := tmp_path / "local" / "state" / "history").parent.mkdir()
    unrelated.touch()

    with pytest.raises(PipxError, match=r"^Refusing to expose"):
        expose_resources_globally(resource_type, local_resource_dir, [resource_path], force=True, suffix=suffix)

    assert (unrelated.exists(), list(local_resource_dir.iterdir()), (unrelated.parent / "demo").exists()) == (
        True,
        [],
        False,
    )


@pytest.mark.parametrize(
    ("resource", "suffix"),
    [
        pytest.param("bin/demo\u200b", "", id="app-with-zero-width-space"),
        pytest.param("bin/demo", "\u200b", id="suffix-with-zero-width-space"),
    ],
)
def test_expose_refuses_name_with_control_characters(tmp_path: Path, resource: str, suffix: str) -> None:
    (resource_path := tmp_path / "venv" / resource).parent.mkdir(parents=True)
    resource_path.touch()
    (local_resource_dir := tmp_path / "local" / "bin").mkdir(parents=True)

    with pytest.raises(PipxError, match=r"^Refusing to expose") as error:
        expose_resources_globally("app", local_resource_dir, [resource_path], force=True, suffix=suffix)

    assert ("\u200b" in str(error.value), list(local_resource_dir.iterdir())) == (False, [])


@pytest.mark.parametrize(
    ("resource", "suffix", "module"),
    [
        pytest.param("bin/enum.py", "", "enum", id="source-module"),
        pytest.param("bin/re.pyc", "", "re", id="bytecode-module"),
        pytest.param("bin/collections/__init__.py", "", "collections", id="package-directory"),
        pytest.param("bin/re", ".py", "re", id="suffix-makes-module"),
        pytest.param("bin/pipx.py", "", "pipx", id="pipx-module"),
        pytest.param("bin/pipx/__init__.py", "", "pipx", id="pipx-package"),
        pytest.param("bin/_sysconfigdata_test.py", "", "_sysconfigdata_test", id="platform-sysconfig-module"),
        pytest.param("bin/_sysconfigdata_test/__init__.py", "", "_sysconfigdata_test", id="platform-sysconfig-package"),
        pytest.param("bin/_ssl.abi3t-x86_64-linux-gnu.so", "", "_ssl", id="stable-posix-extension"),
        pytest.param("bin/_ssl_d.cp314t-win_arm64.pyd", "", "_ssl", id="tagged-windows-debug-extension"),
        pytest.param("bin/_ssl.cp311-mingw_x86_64_ucrt.pyd", "", "_ssl", id="legacy-mingw-extension"),
        pytest.param("bin/_ssl.cp314-mingw_x86_64_ucrt_gnu.pyd", "", "_ssl", id="mingw-extension"),
        pytest.param("bin/_ssl_d.pyd", "", "_ssl", id="untagged-windows-debug-extension"),
        pytest.param("bin/asyncore.py", "", "asyncore", id="python-3.11-module"),
        pytest.param("bin/annotationlib.py", "", "annotationlib", id="python-3.14-module"),
        pytest.param("bin/_sha2.cpython-313-x86_64-linux-gnu.so", "", "_sha2", id="tagged-posix-extension"),
    ],
)
def test_expose_refuses_app_named_like_shadowed_module(
    tmp_path: Path, caplog: pytest.LogCaptureFixture, resource: str, suffix: str, module: str
) -> None:
    (resource_path := tmp_path / "venv" / resource).parent.mkdir(parents=True)
    resource_path.write_text("")
    (tmp_path / "local").mkdir()
    app_path: Final[Path] = tmp_path / "venv" / "bin" / Path(resource).relative_to("bin").parts[0]

    expose_resources_globally("app", tmp_path / "local", [app_path], force=False, suffix=suffix)

    assert (list((tmp_path / "local").iterdir()), f"in place of the {module} module." in caplog.text) == ([], True)


def test_expose_refuses_windows_app_with_case_insensitive_suffix(
    tmp_path: Path, caplog: pytest.LogCaptureFixture, mocker: MockerFixture
) -> None:
    mocker.patch.object(common, "WINDOWS", True)
    (resource_path := tmp_path / "venv" / "_ssl.CP314-WIN_ARM64.PYD").parent.mkdir()
    resource_path.touch()
    (local_resource_dir := tmp_path / "bin").mkdir()

    expose_resources_globally("app", local_resource_dir, [resource_path], force=False)

    assert (list(local_resource_dir.iterdir()), "in place of the _ssl module." in caplog.text) == ([], True)


@pytest.mark.parametrize(
    "name",
    [
        pytest.param("python3.15._pth", id="path-file"),
        pytest.param("PYTHON313._PTH", id="path-file-upper-case"),
        pytest.param("pyvenv.cfg", id="venv-config"),
        pytest.param("pybuilddir.txt", id="build-directory-marker"),
        pytest.param("lib", id="library-directory"),
    ],
)
def test_expose_refuses_app_named_like_interpreter_configuration(
    tmp_path: Path, caplog: pytest.LogCaptureFixture, name: str
) -> None:
    (app_path := tmp_path / "venv" / "bin" / name).parent.mkdir(parents=True)
    app_path.write_text("")
    (tmp_path / "local").mkdir()

    expose_resources_globally("app", tmp_path / "local", [app_path], force=False)

    assert (list((tmp_path / "local").iterdir()), f"Not exposing {name}:" in caplog.text) == ([], True)


@SKIP_IF_WINDOWS
@pytest.mark.parametrize(
    ("owner", "present"),
    [
        pytest.param("app", False, id="owned"),
        pytest.param("other", True, id="different-app"),
    ],
)
def test_expose_removes_only_the_refused_apps_link(tmp_path: Path, owner: str, *, present: bool) -> None:
    source: Final[Path] = tmp_path / "app" / "pybuilddir.txt"
    source.parent.mkdir()
    source.touch()
    (bin_dir := tmp_path / "bin").mkdir()
    destination: Final[Path] = bin_dir / source.name
    destination.symlink_to(tmp_path / owner / source.name)

    expose_resources_globally("app", bin_dir, [source], force=True)

    assert (destination.is_symlink(), source.is_file()) == (present, True)


@pytest.fixture(
    params=[
        pytest.param(False, id="source-name"),
        pytest.param(True, marks=SKIP_IF_WINDOWS, id="resolved-copy-name"),
    ]
)
def refused_copy_app(tmp_path: Path, request: pytest.FixtureRequest) -> Path:
    (source := tmp_path / "source" / "pybuilddir.txt").parent.mkdir()
    source.touch()
    if request.param:
        (alias := source.with_name("alias")).symlink_to(source)
        return alias
    return source


@pytest.mark.usefixtures("pipx_temp_env")
def test_expose_removes_refused_recorded_copy(tmp_path: Path, refused_copy_app: Path, mocker: MockerFixture) -> None:
    mocker.patch.object(common, "can_symlink", autospec=True, return_value=False)
    (bin_dir := tmp_path / "bin").mkdir()
    source: Final[Path] = refused_copy_app.resolve()
    assert publish_copy(refused_copy_app, source, bin_dir / source.name, replace=False)

    expose_resources_globally("app", bin_dir, [refused_copy_app], force=False)

    assert (list(bin_dir.iterdir()), source.is_file()) == ([], True)


@SKIP_IF_WINDOWS
@pytest.mark.usefixtures("pipx_temp_env")
def test_switch_to_symlinks_removes_refused_copy_under_resolved_name(tmp_path: Path) -> None:
    (source := tmp_path / "source" / "pybuilddir.txt").parent.mkdir()
    source.touch()
    (app := source.with_name("alias")).symlink_to(source)
    (bin_dir := tmp_path / "bin").mkdir()
    assert publish_copy(app, source, bin_dir / source.name, replace=False)

    expose_resources_globally("app", bin_dir, [app], force=False)

    assert ([path.name for path in bin_dir.iterdir()], (bin_dir / "alias").readlink()) == (["alias"], app)


@pytest.mark.usefixtures("pipx_temp_env")
def test_expose_removes_refused_copy_under_former_name(tmp_path: Path) -> None:
    (source := tmp_path / "source" / "pybuilddir.txt").parent.mkdir()
    source.touch()
    (bin_dir := tmp_path / "bin").mkdir()
    assert publish_copy(source, source, bin_dir / "pyvenv.cfg", replace=False)

    expose_resources_globally("app", bin_dir, [source], force=False)

    assert list(bin_dir.iterdir()) == []


def test_expose_keeps_unrecorded_copy_of_refused_app(tmp_path: Path) -> None:
    (source := tmp_path / "source" / "pybuilddir.txt").parent.mkdir()
    source.touch()
    (bin_dir := tmp_path / "bin").mkdir()
    (bin_dir / source.name).touch()

    expose_resources_globally("app", bin_dir, [source], force=True)

    assert (bin_dir / source.name).is_file()


@SKIP_IF_WINDOWS
def test_refused_interpreter_config_app_keeps_shebang(tmp_path: Path) -> None:
    (app := tmp_path / "source" / "lib").parent.mkdir()
    app.write_text("#!/usr/bin/python3\n", encoding="utf-8")
    (local_bin := tmp_path / "bin").mkdir()

    expose_resources_globally("app", local_bin, [app], force=False)

    assert (app.read_text(encoding="utf-8"), list(local_bin.iterdir())) == ("#!/usr/bin/python3\n", [])


@SKIP_IF_WINDOWS
def test_expose_refuses_interpreter_config_under_the_copy_name(
    tmp_path: Path, mocker: MockerFixture, caplog: pytest.LogCaptureFixture
) -> None:
    mocker.patch.object(common, "can_symlink", autospec=True, return_value=False)
    (source := tmp_path / "source" / "pyvenv.cfg").parent.mkdir()
    source.touch()
    (app := source.parent / "app").symlink_to(source)

    expose_resources_globally("app", tmp_path / "bin", [app], force=False)

    assert (list((tmp_path / "bin").iterdir()), "Not exposing pyvenv.cfg:" in caplog.text) == ([], True)


def test_expose_refuses_windows_alias_of_interpreter_configuration(
    tmp_path: Path, caplog: pytest.LogCaptureFixture, mocker: MockerFixture
) -> None:
    mocker.patch.object(common, "WINDOWS", True)
    (app_path := tmp_path / "venv" / "lib").parent.mkdir()
    app_path.touch()
    (local_bin := tmp_path / "bin").mkdir()

    expose_resources_globally("app", local_bin, [app_path], force=False, suffix=".")

    assert (list(local_bin.iterdir()), "Not exposing lib.:" in caplog.text) == ([], True)


@pytest.mark.parametrize(
    ("resource_type", "resource", "source", "exposed"),
    [
        pytest.param("app", "bin/enum", "bin/enum", "enum", id="app-without-module-suffix"),
        pytest.param("app", "bin/enum_tool.py", "bin/enum_tool.py", "enum_tool.py", id="app-not-a-stdlib-module"),
        pytest.param("app", "bin/enum.tool.py", "bin/enum.tool.py", "enum.tool.py", id="dotted-app-name"),
        pytest.param(
            "app",
            "bin/_sysconfigdata_test.tool.py",
            "bin/_sysconfigdata_test.tool.py",
            "_sysconfigdata_test.tool.py",
            id="dotted-sysconfig-app-name",
        ),
        pytest.param("app", "bin/tools/__init__.py", "bin/tools", "tools", id="directory-not-a-stdlib-module"),
        pytest.param("man", "share/man/man1/re.py", "share/man/man1/re.py", "man1/re.py", id="man-page"),
    ],
)
def test_expose_keeps_names_that_shadow_no_stdlib_module(
    tmp_path: Path, resource_type: str, resource: str, source: str, exposed: str
) -> None:
    (resource_path := tmp_path / "venv" / resource).parent.mkdir(parents=True)
    resource_path.write_text("")

    expose_resources_globally(resource_type, tmp_path / "local", [tmp_path / "venv" / source], force=False)

    assert (tmp_path / "local" / exposed).exists()


@SKIP_IF_WINDOWS
def test_expose_force_keeps_directory_in_place_of_app(tmp_path: Path) -> None:
    (app_path := tmp_path / "venv" / "demo").parent.mkdir()
    app_path.write_text("#!/bin/sh\n")
    (kept := tmp_path / "bin" / "demo" / "keep").parent.mkdir(parents=True)
    kept.touch()

    assert (expose_resources_globally("app", tmp_path / "bin", [app_path], force=True), kept.exists()) == (
        [kept.parent],
        True,
    )


@pytest.mark.usefixtures("pipx_temp_env")
def test_expose_copies_when_directory_refuses_symlinks(tmp_path: Path, mocker: MockerFixture) -> None:
    mocker.patch.object(common, "WINDOWS", True)
    mocker.patch.object(Path, "symlink_to", autospec=True, side_effect=PermissionError)
    (source := tmp_path / "source" / "example").parent.mkdir()
    source.write_bytes(b"original")
    directory: Final[Path] = tmp_path / "commands"

    assert not expose_resources_globally("app", directory, [source], force=False)

    destination: Final[Path] = directory / "example"
    assert (destination.is_symlink(), destination.read_bytes(), copy_source(destination)) == (
        False,
        b"original",
        source.resolve(),
    )


def test_missing_app_source_cannot_claim_existing_link(tmp_path: Path, exposed_symlink: Path) -> None:
    previous: Final[Path] = exposed_symlink.readlink()

    assert expose_resources_globally("app", exposed_symlink.parent, [tmp_path / exposed_symlink.name], force=False) == [
        exposed_symlink
    ]

    assert exposed_symlink.readlink() == previous


@pytest.mark.parametrize("operation", ["symlink_to", "replace"])
def test_expose_keeps_previous_link_when_replacement_fails(
    tmp_path: Path, exposed_symlink: Path, mocker: MockerFixture, operation: str
) -> None:
    (source := tmp_path / exposed_symlink.name).touch()
    previous: Final[Path] = exposed_symlink.readlink()
    mocker.patch.object(Path, operation, autospec=True, side_effect=PermissionError("publishing failed"))

    with pytest.raises(PermissionError, match="publishing failed"):
        expose_resources_globally("app", exposed_symlink.parent, [source], force=True)

    assert (exposed_symlink.readlink(), list(exposed_symlink.parent.iterdir())) == (previous, [exposed_symlink])


def test_expose_replaces_existing_link(tmp_path: Path, exposed_symlink: Path) -> None:
    (source := tmp_path / exposed_symlink.name).touch()

    assert expose_resources_globally("app", exposed_symlink.parent, [source], force=True) == []

    assert exposed_symlink.samefile(source)


@pytest.fixture
def exposed_symlink(tmp_path: Path) -> Path:
    (bin_dir := tmp_path / "bin").mkdir()
    if not common.can_symlink(bin_dir):
        pytest.skip("this directory does not allow symlinks")
    (previous := tmp_path / "previous").touch()
    (exposed := bin_dir / "app").symlink_to(previous)
    return exposed


@SKIP_IF_WINDOWS
@pytest.mark.parametrize(
    ("resource_type", "resource", "exposed"),
    [
        pytest.param("app", "bin/tool", "tool", id="app"),
        pytest.param("man", "share/man/man1/tool.1", "man1/tool.1", id="man"),
        pytest.param(
            "completion", "share/bash-completion/completions/tool", "bash-completion/completions/tool", id="completion"
        ),
    ],
)
@pytest.mark.usefixtures("pipx_temp_env")
def test_expose_keeps_link_to_resource_another_venv_is_replacing(
    tmp_path: Path, resource_type: str, resource: str, exposed: str
) -> None:
    (CTX.venvs / "holder").mkdir(parents=True)
    (path := CTX.venvs / "other" / resource).parent.mkdir(parents=True)
    path.touch()
    (link := tmp_path / exposed).parent.mkdir(parents=True, exist_ok=True)
    link.symlink_to(held := CTX.venvs / "holder" / resource)

    assert (expose_resources_globally(resource_type, tmp_path, [path], force=False), link.readlink()) == ([link], held)


@SKIP_IF_WINDOWS
@pytest.mark.usefixtures("pipx_temp_env")
def test_expose_force_replaces_link_to_resource_another_venv_is_replacing(tmp_path: Path) -> None:
    (CTX.venvs / "holder").mkdir(parents=True)
    (path := CTX.venvs / "other" / "bin" / "tool").parent.mkdir(parents=True)
    path.touch()
    (link := tmp_path / "tool").symlink_to(CTX.venvs / "holder" / "bin" / "tool")

    assert (expose_resources_globally("app", tmp_path, [path], force=True), link.readlink()) == ([], path)


_HELD_RESOURCES: Final[list[pytest.ParameterSet]] = [
    pytest.param("app", "bin/tool", "tool", "app_paths", id="app"),
    pytest.param("man", "share/man/man1/tool.1", "man1/tool.1", "man_paths", id="man"),
    pytest.param(
        "completion",
        "share/bash-completion/completions/tool",
        "bash-completion/completions/tool",
        "completion_paths",
        id="completion",
    ),
]


@SKIP_IF_WINDOWS
@pytest.mark.parametrize(("resource_type", "resource", "exposed", "field"), _HELD_RESOURCES)
@pytest.mark.usefixtures("pipx_temp_env")
def test_expose_keeps_link_to_resource_its_venv_still_records(
    tmp_path: Path, resource_type: str, resource: str, exposed: str, field: str
) -> None:
    (held := CTX.venvs / "holder" / resource).parent.mkdir(parents=True)
    _write_holder_metadata({field: [held]})
    (path := CTX.venvs / "other" / resource).parent.mkdir(parents=True)
    path.touch()
    (link := tmp_path / exposed).parent.mkdir(parents=True, exist_ok=True)
    link.symlink_to(held)

    assert (expose_resources_globally(resource_type, tmp_path, [path], force=False), link.readlink()) == ([link], held)


def _write_holder_metadata(recorded: dict[str, list[Path]], *, injected: bool = False) -> None:
    metadata: Final[PipxMetadata] = PipxMetadata(CTX.venvs / "holder", read=False)
    main_package: Final[PackageInfo] = replace(metadata.main_package, package="holder", package_or_url="holder")
    resources: Final[PackageResources] = replace(main_package.resources, **recorded)
    if injected:
        metadata.main_package = main_package
        metadata.injected_packages = {"extra": replace(main_package, package="extra", resources=resources)}
    else:
        metadata.main_package = replace(main_package, resources=resources)
    metadata.write()


@SKIP_IF_WINDOWS
@pytest.mark.usefixtures("pipx_temp_env")
def test_expose_keeps_link_to_app_an_injected_package_still_records(tmp_path: Path) -> None:
    (held := CTX.venvs / "holder" / "bin" / "tool").parent.mkdir(parents=True)
    _write_holder_metadata({"app_paths": [held]}, injected=True)
    (path := CTX.venvs / "other" / "bin" / "tool").parent.mkdir(parents=True)
    path.touch()
    (link := tmp_path / "tool").symlink_to(held)

    assert (expose_resources_globally("app", tmp_path, [path], force=False), link.readlink()) == ([link], held)


@SKIP_IF_WINDOWS
@pytest.mark.parametrize(("resource_type", "resource", "exposed", "field"), _HELD_RESOURCES)
@pytest.mark.usefixtures("pipx_temp_env")
def test_expose_replaces_link_to_resource_its_venv_dropped(
    tmp_path: Path, resource_type: str, resource: str, exposed: str, field: str
) -> None:
    (CTX.venvs / "holder" / "bin").mkdir(parents=True)
    _write_holder_metadata({field: [CTX.venvs / "holder" / "bin" / "holder"]})
    (path := CTX.venvs / "other" / resource).parent.mkdir(parents=True)
    path.touch()
    (link := tmp_path / exposed).parent.mkdir(parents=True, exist_ok=True)
    link.symlink_to(CTX.venvs / "holder" / resource)

    assert (expose_resources_globally(resource_type, tmp_path, [path], force=False), link.readlink()) == ([], path)


@SKIP_IF_WINDOWS
@pytest.mark.usefixtures("pipx_temp_env")
def test_expose_warns_that_held_link_target_is_missing(tmp_path: Path, caplog: pytest.LogCaptureFixture) -> None:
    (CTX.venvs / "holder").mkdir(parents=True)
    (path := CTX.venvs / "other" / "bin" / "tool").parent.mkdir(parents=True)
    path.touch()
    (tmp_path / "tool").symlink_to(CTX.venvs / "holder" / "bin" / "tool")

    expose_resources_globally("app", tmp_path, [path], force=False)

    assert "which is missing" in " ".join(caplog.text.split())


@SKIP_IF_WINDOWS
@pytest.mark.parametrize(
    "target",
    [
        pytest.param("venvs/removed/bin/tool", id="removed-venv"),
        pytest.param("venvs/other/bin/renamed", id="own-venv"),
        pytest.param("venvs/removed", id="venv-dir"),
        pytest.param("trash/tool", id="outside-venvs"),
        pytest.param("../../tool", id="loop"),
    ],
)
@pytest.mark.usefixtures("pipx_temp_env")
def test_expose_replaces_left_over_link(tmp_path: Path, target: str) -> None:
    (path := CTX.venvs / "other" / "bin" / "tool").parent.mkdir(parents=True)
    path.touch()
    (link := tmp_path / "tool").symlink_to(CTX.venvs.parent / target)

    assert (expose_resources_globally("app", tmp_path, [path], force=False), link.readlink()) == ([], path)


@SKIP_IF_WINDOWS
@pytest.mark.usefixtures("pipx_temp_env")
def test_remove_stale_venv_resources_keeps_files_pipx_does_not_own(capsys: pytest.CaptureFixture[str]) -> None:
    assert run_pipx_cli(["install", "pycowsay"]) == 0
    capsys.readouterr()
    venv: Final[Venv] = Venv(CTX.venvs / "pycowsay")
    (owned := CTX.bin_dir / "stale-owned").symlink_to(venv.pipx_metadata.main_package.resources.app_paths[0])
    (replaced := CTX.bin_dir / "stale-replaced").write_text("belongs to the user")

    remove_stale_venv_resources({owned, replaced}, venv, CTX.bin_dir, CTX.man_dir)

    assert (owned.exists(), replaced.read_text()) == (False, "belongs to the user")


# pipx parses a binary it did not create as if it were a launcher, so the bytes trailing a stray "#!" reach
# os.fsdecode and stat as an interpreter path. Windows rejects the undecodable one, every platform the NUL.
@pytest.mark.parametrize(
    "payload",
    [
        pytest.param(b"MZ\x90\x00\x03#!\xff\xfe\x80\x81 more binary\n", id="undecodable-interpreter"),
        pytest.param(b"MZ\x90\x00\x03#!/opt/no\x00pe/bin/python\n", id="nul-in-interpreter"),
    ],
)
def test_get_exposed_paths_ignores_foreign_binary(tmp_path: Path, mocker: MockerFixture, payload: bytes) -> None:
    # Only copy-based environments read a shebang to establish ownership, so without this the symlink branch
    # short-circuits the scan and the parse under test never runs off Windows.
    mocker.patch.object(common, "can_symlink", autospec=True, return_value=False)
    (venv_resource_path := tmp_path / "venv_bin").mkdir()
    (local_resource_dir := tmp_path / "bin").mkdir()
    (foreign := local_resource_dir / "foreign.exe").write_bytes(payload)

    assert foreign not in get_exposed_paths_for_package(venv_resource_path, local_resource_dir)


@pytest.mark.parametrize(
    "interpreter",
    [
        pytest.param(r"\\files.invalid\share\python.exe", id="unc"),
        pytest.param("//files.invalid/share/python.exe", id="unc-forward-slashes"),
        pytest.param(r"\\?\UNC\files.invalid\share\python.exe", id="extended-unc"),
        pytest.param("C:/elsewhere/python.exe", id="drive-letter"),
    ],
)
def test_get_exposed_paths_does_not_stat_windows_shebang(
    tmp_path: Path, mocker: MockerFixture, interpreter: str
) -> None:
    mocker.patch.object(common, "WINDOWS", True)
    mocker.patch.object(common, "can_symlink", autospec=True, return_value=False)
    directory_id = mocker.patch.object(common, "_directory_id", autospec=True, return_value=(0, 0))
    (venv_resource_path := tmp_path / "venv_bin").mkdir()
    (local_resource_dir := tmp_path / "bin").mkdir()
    (local_resource_dir / "tool").write_text(f"#!{interpreter}\n")

    assert get_exposed_paths_for_package(venv_resource_path, local_resource_dir) == set()
    directory_id.assert_not_called()


@pytest.fixture(params=[True, False], ids=["published", "manual-copy"])
def exposed_copy(
    request: pytest.FixtureRequest, pipx_temp_env: None, tmp_path: Path, mocker: MockerFixture
) -> tuple[Path, bool]:
    del pipx_temp_env
    mocker.patch.object(common, "can_symlink", autospec=True, return_value=False)
    (source := tmp_path / "venv_bin" / "tool").parent.mkdir()
    source.write_text("hello", encoding="utf-8")
    (exposed := tmp_path / "bin").mkdir()
    if request.param:
        expose_resources_globally("app", exposed, [source], force=False)
    else:
        (exposed / source.name).write_text("hello", encoding="utf-8")
    return exposed / source.name, bool(request.param)


def test_get_exposed_paths_requires_copy_receipt(exposed_copy: tuple[Path, bool]) -> None:
    destination, published = exposed_copy

    assert (
        destination in get_exposed_paths_for_package(destination.parent.parent / "venv_bin", destination.parent)
    ) is published


@SKIP_IF_WINDOWS
def test_get_exposed_paths_matches_dangling_link_to_missing_venv_dir(tmp_path: Path) -> None:
    venv_bin: Final[Path] = tmp_path / "home" / "venvs" / "pycowsay" / "bin"
    (local_bin := tmp_path / "bin").mkdir()
    (exposed := local_bin / "pycowsay").symlink_to(venv_bin / "pycowsay")

    assert exposed in get_exposed_paths_for_package(venv_bin, local_bin)


@SKIP_IF_WINDOWS
def test_get_exposed_paths_matches_dangling_link_under_symlinked_home(tmp_path: Path) -> None:
    (real_root := tmp_path / "real-home").mkdir()
    (home := tmp_path / "home-link").symlink_to(real_root, target_is_directory=True)
    venv_bin: Final[Path] = home / "venvs" / "pycowsay" / "bin"
    (local_bin := tmp_path / "bin").mkdir()
    (exposed := local_bin / "pycowsay").symlink_to(real_root / "venvs" / "pycowsay" / "bin" / "pycowsay")

    assert exposed in get_exposed_paths_for_package(venv_bin, local_bin)


@SKIP_IF_WINDOWS
@pytest.mark.usefixtures("pipx_temp_env")
def test_copied_resource_drops_special_mode_bits(tmp_path: Path, mocker: MockerFixture) -> None:
    mocker.patch.object(common, "can_symlink", autospec=True, return_value=False)
    (source := tmp_path / "man1" / "example.1").parent.mkdir()
    source.write_text("manual page", encoding="utf-8")
    source.chmod(0o6755)
    exposed: Final[Path] = tmp_path / "man"

    assert not expose_resources_globally("man", exposed, [source], force=False)

    assert stat.S_IMODE((exposed / "man1" / source.name).stat().st_mode) == 0o755


@SKIP_IF_WINDOWS
def test_get_exposed_paths_matches_venv_reached_through_symlinked_dir(tmp_path: Path) -> None:
    (venv_resource_path := tmp_path / "venv_bin").mkdir()
    (alias := tmp_path / "alias").symlink_to(venv_resource_path)
    (local_resource_dir := tmp_path / "bin").mkdir()
    (exposed_app := local_resource_dir / "myapp").symlink_to(venv_resource_path / "myapp")

    assert get_exposed_paths_for_package(alias, local_resource_dir) == {exposed_app}


@SKIP_IF_WINDOWS
def test_get_exposed_paths_ignores_symlink_into_removed_dir(tmp_path: Path) -> None:
    (venv_resource_path := tmp_path / "venv_bin").mkdir()
    (local_resource_dir := tmp_path / "bin").mkdir()
    (local_resource_dir / "myapp").symlink_to(tmp_path / "removed" / "myapp")

    assert get_exposed_paths_for_package(venv_resource_path, local_resource_dir) == set()


def test_get_exposed_paths_ignores_unreadable_copy(tmp_path: Path, mocker: MockerFixture) -> None:
    mocker.patch.object(common, "can_symlink", autospec=True, return_value=False)
    (venv_resource_path := tmp_path / "venv_bin").mkdir()
    (local_resource_dir := tmp_path / "bin").mkdir()
    (local_resource_dir / "myapp").mkdir()

    assert get_exposed_paths_for_package(venv_resource_path, local_resource_dir) == set()


@pytest.mark.usefixtures("pipx_temp_env")
def test_reuse_resource_dir_scans_skips_copy_removed_after_scan(tmp_path: Path, mocker: MockerFixture) -> None:
    mocker.patch.object(common, "can_symlink", autospec=True, return_value=False)
    (source := tmp_path / "venv_man1" / "myapp.1").parent.mkdir()
    source.write_text("page", encoding="utf-8")
    local_resource_dir: Final[Path] = tmp_path / "man1"
    expose_resources_globally("app", local_resource_dir, [source], force=False)
    copy: Final[Path] = local_resource_dir / source.name

    with reuse_resource_dir_scans():
        assert get_exposed_paths_for_package(source.parent, local_resource_dir) == {copy}
        copy.unlink()
        exposed: Final[set[Path]] = get_exposed_paths_for_package(source.parent, local_resource_dir)

    assert exposed == set()


@pytest.mark.parametrize(
    ("name", "windows", "expected"),
    [
        pytest.param("pycowsay", False, "pycowsay@1", id="posix-plain"),
        pytest.param("pip3.14", False, "pip3.14@1", id="posix-dotted"),
        pytest.param("tool.exe", False, "tool.exe@1", id="posix-exe-is-part-of-name"),
        pytest.param("pip3.14.exe", True, "pip3.14@1.exe", id="windows-exe"),
        pytest.param("tool.CMD", True, "tool@1.CMD", id="windows-cmd-any-case"),
        pytest.param("pip3.14", True, "pip3.14@1", id="windows-dotted-without-extension"),
        pytest.param("hello.py", True, "hello@1.py", id="windows-script-extension"),
        pytest.param("hello.ps1", True, "hello@1.ps1", id="windows-extension-outside-pathext"),
        pytest.param("hello.py", False, "hello.py@1", id="posix-script-extension"),
    ],
)
def test_add_suffix(mocker: MockerFixture, name: str, windows: bool, expected: str) -> None:
    mocker.patch.object(common, "WINDOWS", windows)
    assert add_suffix(name, "@1") == expected


@pytest.mark.parametrize(
    ("name", "windows", "exposed"),
    [
        pytest.param("json.py", True, False, id="windows-plain"),
        pytest.param("json.py.", True, False, id="windows-trailing-dot"),
        pytest.param("json.py ", True, False, id="windows-trailing-space"),
        pytest.param("json.PY", True, False, id="windows-uppercase-suffix"),
        pytest.param("json.py.", False, True, id="posix-trailing-dot", marks=SKIP_IF_WINDOWS),
        pytest.param("demo.py.", True, True, id="windows-non-stdlib"),
    ],
)
def test_expose_app_refuses_win32_trailing_dot_shadow(
    mocker: MockerFixture, tmp_path: Path, name: str, windows: bool, exposed: bool
) -> None:
    mocker.patch.object(common, "WINDOWS", windows)
    mocker.patch.object(common, "can_symlink", autospec=True, return_value=False)
    (app_path := tmp_path / "venv_bin" / name).parent.mkdir()
    app_path.write_text("", encoding="utf-8")

    expose_resources_globally("app", tmp_path / "bin", [app_path], force=False)

    assert any((tmp_path / "bin").glob("*")) is exposed


@SKIP_IF_WINDOWS
@pytest.mark.parametrize(
    ("name", "copies"),
    [pytest.param("example", ["example"], id="ordinary"), pytest.param("json.py", [], id="shadowed")],
)
def test_expose_checks_the_resolved_copy_name(
    tmp_path: Path, mocker: MockerFixture, name: str, copies: list[str]
) -> None:
    mocker.patch.object(common, "can_symlink", autospec=True, return_value=False)
    (source := tmp_path / "source" / name).parent.mkdir()
    source.touch()
    (alias := source.parent / "alias").symlink_to(source)
    exposed: Final[Path] = tmp_path / "bin"

    expose_resources_globally("app", exposed, [alias], force=False)

    assert sorted(path.name for path in exposed.iterdir()) == copies


_NAME_BY_BACKEND: Final[list[pytest.ParameterSet]] = [
    pytest.param("pip", None, "", "Foo_Bar.X", id="pip-keeps-declared-name"),
    pytest.param("pip", None, "[extra]", "Foo_Bar.X", id="pip-with-extras"),
    pytest.param("uv", None, "[extra]", "foo-bar-x", id="uv-normalizes-name"),
    pytest.param(None, "uv", "", "foo-bar-x", id="uv-from-environment"),
]


@pytest.mark.parametrize(("backend", "env_backend", "extras", "expected"), _NAME_BY_BACKEND)
def test_package_name_from_spec_reads_static_name_without_building(
    tmp_path: Path, backend: str | None, env_backend: str | None, extras: str, expected: str
) -> None:
    # the build requirement does not exist, so any attempt to build the project would fail
    (tmp_path / "pyproject.toml").write_text(
        '[build-system]\nrequires = ["no-such-build-backend"]\nbuild-backend = "hatchling.build"\n'
        '[project]\nname = "Foo_Bar.X"\n',
        encoding="utf-8",
    )

    assert (
        package_name_from_spec(
            f"{tmp_path}{extras}",
            sys.executable,
            pip_args=[],
            verbose=False,
            backend=BackendOptions(cli=backend, env=env_backend),
        )
        == expected
    )


@pytest.mark.parametrize(("backend", "env_backend", "extras", "expected"), _NAME_BY_BACKEND)
def test_package_name_from_spec_reads_wheel_metadata_without_installing(
    make_wheel: Callable[[dict[str, str]], Path],
    backend: str | None,
    env_backend: str | None,
    extras: str,
    expected: str,
) -> None:
    # without a WHEEL file no installer accepts the archive, so installing it to learn the name would fail
    wheel: Final[Path] = make_wheel({"foo_bar_x-1.dist-info/METADATA": "Name: Foo_Bar.X\n"})

    assert (
        package_name_from_spec(
            f"{wheel}{extras}",
            sys.executable,
            pip_args=[],
            verbose=False,
            backend=BackendOptions(cli=backend, env=env_backend),
        )
        == expected
    )


@SKIP_IF_WINDOWS
@pytest.mark.parametrize(
    "package_spec",
    [
        pytest.param("https://files.example/acme_tool-1.0-py3-none-any.whl", id="wheel-url"),
        pytest.param("acme-tool @ https://files.example/acme_tool-1.0-py3-none-any.whl", id="pep508-wheel-url"),
        pytest.param("git+https://git.example/acme-tool.git", id="vcs-url"),
    ],
)
@pytest.mark.usefixtures("lookalikes_below_cwd", "probe_venv")
def test_package_name_from_spec_ignores_files_below_cwd_named_like_url(package_spec: str) -> None:
    assert (
        package_name_from_spec(
            package_spec, sys.executable, pip_args=[], verbose=False, backend=DEFAULT_BACKEND_OPTIONS
        )
        == "acme-tool"
    )


@pytest.fixture
def lookalikes_below_cwd(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    # Path() collapses the URL's // so each file sits at the relative path one of the URLs below spells
    monkeypatch.chdir(tmp_path)
    for url_prefix in ("https:/files.example", "acme-tool @ https:/files.example"):
        (directory := tmp_path / url_prefix).mkdir(parents=True)
        with zipfile.ZipFile(directory / "acme_tool-1.0-py3-none-any.whl", "w") as archive:
            archive.writestr("x-0.dist-info/METADATA", "Name: other-app\n")
    (project := tmp_path / "git+https:/git.example/acme-tool.git").mkdir(parents=True)
    (project / "pyproject.toml").write_text(
        '[build-system]\nrequires = ["hatchling"]\nbuild-backend = "hatchling.build"\n[project]\nname = "other-app"\n',
        encoding="utf-8",
    )


@pytest.fixture
def probe_venv(mocker: MockerFixture) -> MockType:
    venv: Final[MockType] = mocker.patch.object(common, "Venv", autospec=True)
    # Python 3.11's create_autospec drops a return value passed as a keyword for a child method
    venv.return_value.install_package_no_deps.return_value = "acme-tool"
    return venv


def test_package_name_from_spec_creates_probe_venv_with_pip_args(probe_venv: MockType) -> None:
    package_name_from_spec(
        "https://files.example/acme_tool-1.0-py3-none-any.whl",
        sys.executable,
        pip_args=["--index-url", "https://mirror.example/simple"],
        verbose=False,
        backend=DEFAULT_BACKEND_OPTIONS,
    )

    probe_venv.return_value.create_venv.assert_called_once_with(
        venv_args=[], pip_args=["--index-url", "https://mirror.example/simple"]
    )


@pytest.mark.usefixtures("pipx_temp_env")
def test_package_name_from_spec_builds_setup_py_project(local_extras_project: Path) -> None:
    assert (
        package_name_from_spec(
            f"{local_extras_project}[cow]", sys.executable, pip_args=[], verbose=False, backend=DEFAULT_BACKEND_OPTIONS
        )
        == "repeatme"
    )


@SKIP_IF_WINDOWS
@pytest.mark.usefixtures("app_named_before_last_dot")
def test_list_accepts_app_named_before_last_dot(capsys: pytest.CaptureFixture[str]) -> None:
    capsys.readouterr()

    assert not run_pipx_cli(["list"])

    assert "unexpected location" not in capsys.readouterr().out


@pytest.fixture
def app_named_before_last_dot(
    pipx_temp_env: None,  # ruff:ignore[unused-function-parameter]  # the temp env must be active while installing
    dotted_app_wheel: Path,
) -> None:
    assert not run_pipx_cli(["install", "--suffix=@1", str(dotted_app_wheel)])
    # the name pipx 1.17.14 gave the app, with the suffix before the last dot
    (CTX.bin_dir / "tool.12@1").rename(CTX.bin_dir / "tool@1.12")


@SKIP_IF_WINDOWS
@pytest.mark.usefixtures("app_named_before_last_dot")
def test_expose_warns_when_renaming_app_named_before_last_dot(caplog: pytest.LogCaptureFixture) -> None:
    assert not run_pipx_cli(["upgrade", "foo-bar-x@1"])

    assert "Renamed tool@1.12 to tool.12@1" in caplog.text


@pytest.mark.parametrize(
    "command",
    [
        pytest.param(["uninstall", "foo-bar-x@1"], id="uninstall"),
        pytest.param(["uninstall-all"], id="uninstall-all"),
        pytest.param(["reinstall-all"], id="reinstall-all"),
        pytest.param(["upgrade-all"], id="upgrade-all"),
    ],
)
@pytest.mark.usefixtures("pipx_temp_env")
def test_unrecorded_legacy_copy_is_preserved(mocker: MockerFixture, dotted_app_wheel: Path, command: list[str]) -> None:
    mocker.patch.object(common, "can_symlink", autospec=True, return_value=False)
    assert not run_pipx_cli(["install", "--suffix=@1", str(dotted_app_wheel)])
    legacy: Final[Path] = (CTX.bin_dir / "tool.12@1").rename(CTX.bin_dir / "tool@1.12")

    assert not run_pipx_cli(command)

    assert legacy.is_file()


@pytest.mark.parametrize(
    ("command", "message"),
    [
        pytest.param(["uninstall", "pycowsay"], "Nothing to uninstall for pycowsay", id="uninstall"),
        pytest.param(["reinstall", "pycowsay"], "Nothing to reinstall for pycowsay", id="reinstall"),
        pytest.param(
            ["inject", "pycowsay", "isort"], "Can't inject 'isort' into nonexistent Virtual Environment", id="inject"
        ),
        pytest.param(["uninject", "pycowsay", "isort"], "Virtual environment pycowsay does not exist.", id="uninject"),
        pytest.param(["install", "pycowsay"], "Cannot install pycowsay:", id="install"),
        pytest.param(["runpip", "pycowsay", "list"], "pipx has no venv for 'pycowsay'", id="runpip"),
    ],
)
@pytest.mark.usefixtures("pipx_temp_env")
def test_command_reports_a_store_entry_that_is_not_a_directory(
    command: list[str], message: str, capsys: pytest.CaptureFixture[str]
) -> None:
    entry: Final[Path] = CTX.venvs / "pycowsay"
    entry.parent.mkdir(parents=True, exist_ok=True)
    entry.write_text("keep me", encoding="utf-8")

    assert run_pipx_cli(command) == 1

    output = capsys.readouterr()
    assert message in " ".join((output.out + output.err).split())
    assert entry.read_text(encoding="utf-8") == "keep me"


@pytest.mark.usefixtures("pipx_temp_env")
def test_install_reports_a_dangling_store_link(capsys: pytest.CaptureFixture[str]) -> None:
    entry: Final[Path] = CTX.venvs / "pycowsay"
    entry.parent.mkdir(parents=True, exist_ok=True)
    entry.symlink_to(entry.with_name("gone"), target_is_directory=True)

    assert run_pipx_cli(["install", "pycowsay"]) == 1

    output = capsys.readouterr()
    assert "Cannot install pycowsay:" in " ".join((output.out + output.err).split())
    assert entry.is_symlink()


@pytest.mark.parametrize(
    "command",
    [
        pytest.param(["install", "--force", "pycowsay"], id="install-force"),
        pytest.param(["reinstall", "pycowsay"], id="reinstall"),
    ],
)
def test_command_reports_a_file_blocking_the_trash_directory(
    command: list[str], installed_pycowsay: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    recorded: Final[bytes] = (metadata := installed_pycowsay / "pipx_metadata.json").read_bytes()
    CTX.trash.write_text("keep me", encoding="utf-8")

    assert run_pipx_cli(command) == 1

    output = capsys.readouterr()
    assert output.err.startswith(f"Cannot create {CTX.trash}:")
    assert "move the file blocking the directory" in output.err
    assert CTX.trash.read_text(encoding="utf-8") == "keep me"
    assert metadata.read_bytes() == recorded


@pytest.mark.parametrize(
    "command",
    [
        pytest.param(["uninstall", "foo-bar-x@2"], id="uninstall"),
        pytest.param(["reinstall", "foo-bar-x@2"], id="reinstall"),
        pytest.param(["unexpose", "foo-bar-x@2"], id="unexpose"),
    ],
)
def test_copied_static_app_of_unsuffixed_venv_survives_suffixed_removal(
    static_scripts_wheel: Path, command: list[str]
) -> None:
    assert not run_pipx_cli(["install", str(static_scripts_wheel)])
    assert not run_pipx_cli(["install", "--suffix=@2", str(static_scripts_wheel)])

    assert not run_pipx_cli(command)

    assert (CTX.bin_dir / "run.cmd").read_text(encoding="utf-8") == "echo static\n"


@pytest.fixture
def static_scripts_wheel(
    pipx_temp_env: None,  # ruff:ignore[unused-function-parameter]  # the temp env must be active while installing
    mocker: MockerFixture,
    make_wheel: Callable[[dict[str, str]], Path],
) -> Path:
    # scripts without a shebang copy byte for byte, so nothing in a copy says which venv exposed it
    mocker.patch.object(common, "can_symlink", autospec=True, return_value=False)
    return make_wheel({
        "foo_bar_x-1.data/scripts/run": "echo static\n",
        "foo_bar_x-1.data/scripts/run.2": "echo static\n",
        "foo_bar_x-1.data/scripts/run.cmd": "echo static\n",
        "foo_bar_x-1.dist-info/METADATA": "Metadata-Version: 2.1\nName: foo-bar-x\nVersion: 1\n",
        "foo_bar_x-1.dist-info/WHEEL": "Wheel-Version: 1.0\nRoot-Is-Purelib: true\nTag: py3-none-any\n",
        "foo_bar_x-1.dist-info/RECORD": "",
    })


def test_copied_static_app_of_unsuffixed_venv_survives_suffixed_uninject(
    static_scripts_wheel: Path, empty_project_wheel: Path
) -> None:
    assert not run_pipx_cli(["install", str(static_scripts_wheel)])
    assert not run_pipx_cli(["install", "--suffix=@2", str(empty_project_wheel)])
    assert not run_pipx_cli(["inject", "empty-project@2", str(static_scripts_wheel), "--include-apps", "--with-suffix"])

    assert not run_pipx_cli(["uninject", "empty-project@2", "foo-bar-x"])

    assert (CTX.bin_dir / "run.cmd").read_text(encoding="utf-8") == "echo static\n"


@pytest.mark.parametrize(
    "command",
    [
        pytest.param(["uninstall", "foo-bar-xb"], id="uninstall"),
        pytest.param(["reinstall", "foo-bar-xb"], id="reinstall"),
    ],
)
def test_copied_static_app_named_like_another_venvs_legacy_name_survives(
    static_scripts_wheel: Path, command: list[str]
) -> None:
    # runb.2 is both the name pipx 1.17.14 gave run.2 under suffix b and the name run gets under suffix b.2
    assert not run_pipx_cli(["install", "--suffix=b", str(static_scripts_wheel)])
    assert not run_pipx_cli(["install", "--suffix=b.2", str(static_scripts_wheel)])

    assert not run_pipx_cli(command)

    assert (CTX.bin_dir / "runb.2").read_text(encoding="utf-8") == "echo static\n"


@SKIP_IF_WINDOWS
@pytest.mark.parametrize(
    ("entry", "expected"),
    [
        pytest.param("alias/venv/bin/tool", True, id="home-alias"),
        pytest.param("home/venv/bin/tool", True, id="cache-linked-file"),
        pytest.param("other/venv/bin/tool", False, id="different-home"),
    ],
)
def test_venv_resource_path_checks_resolved_parent(tmp_path: Path, entry: str, expected: bool) -> None:
    (bin_dir := tmp_path / "home" / "venv" / "bin").mkdir(parents=True)
    (tmp_path / "alias").symlink_to(tmp_path / "home", target_is_directory=True)
    (cache_file := tmp_path / "cache-file").touch()
    (bin_dir / "tool").symlink_to(cache_file)

    assert is_venv_resource_path(tmp_path / entry, bin_dir, bin_dir.parent) is expected


def test_venv_resource_path_requires_absolute_entry(tmp_path: Path) -> None:
    assert not is_venv_resource_path(Path("tool"), tmp_path, tmp_path.parent)


def test_venv_resource_path_handles_resolution_error(tmp_path: Path, mocker: MockerFixture) -> None:
    mocker.patch.object(Path, "resolve", autospec=True, side_effect=OSError("resolution failed"))

    assert not is_venv_resource_path(tmp_path / "tool", tmp_path, tmp_path.parent)


def test_venv_resource_directory_must_belong_to_environment(tmp_path: Path) -> None:
    (venv_root := tmp_path / "venv").mkdir()
    (outside := tmp_path / "other").mkdir()
    (outside / "resource").touch()

    assert not is_venv_resource_path(outside / "resource", outside, venv_root)


@pytest.mark.parametrize(
    ("make_interpreter", "expected"),
    [
        pytest.param(lambda: CTX.standalone_python_cachedir / "3.12" / "bin" / "python", True, id="cached-standalone"),
        pytest.param(
            lambda: CTX.home / "other" / ".." / "py" / "3.12" / "bin" / "python", True, id="unnormalized-standalone"
        ),
        pytest.param(lambda: CTX.home / "pyenv" / "3.12" / "bin" / "python", False, id="sibling-prefix-directory"),
        pytest.param(lambda: CTX.standalone_python_cachedir, False, id="standalone-cache-root"),
        pytest.param(lambda: CTX.standalone_python_cachedir / "3.12\x00" / "python", False, id="nul-byte-path"),
        pytest.param(lambda: Path("py/3.12/bin/python"), False, id="relative-path"),
        pytest.param(lambda: None, False, id="missing-source-interpreter"),
    ],
)
def test_get_venv_summary_marks_only_standalone_interpreters(
    monkeypatch: pytest.MonkeyPatch, make_interpreter: Callable[[], Path | None], *, expected: bool
) -> None:
    venv_dir: Final[Path] = _write_summary_venv(CTX.venvs / "demo", make_interpreter())
    monkeypatch.chdir(CTX.home)

    summary, problems = get_venv_summary(venv_dir)

    assert (problems.any_(), "(standalone)" in summary) == (False, expected)


def _write_summary_venv(venv_dir: Path, source_interpreter: Path | None) -> Path:
    venv: Final[Venv] = Venv(venv_dir)
    venv.python_path.parent.mkdir(parents=True)
    venv.python_path.touch()
    metadata: Final[PipxMetadata] = PipxMetadata(venv_dir, read=False)
    metadata.main_package = replace(metadata.main_package, package="demo", package_or_url="demo", package_version="1.0")
    metadata.python_version = "Python 3.12.0"
    metadata.source_interpreter = source_interpreter
    metadata.write()
    return venv_dir


@pytest.mark.parametrize(
    "link_to_shared_page", [pytest.param(Path.hardlink_to, id="hardlink"), pytest.param(Path.symlink_to, id="symlink")]
)
def test_new_install_summary_reports_shared_man_page_owned_by_another_venv(
    man_page_exposure: ManPageExposure, shared_man_page: Path, link_to_shared_page: Callable[[Path, Path], None]
) -> None:
    link_to_shared_page(man_page_exposure.page, shared_man_page)
    (other_page := CTX.venvs / "other" / "share" / "man" / "man6" / "tool.6").parent.mkdir(parents=True)
    link_to_shared_page(other_page, shared_man_page)
    man_page_exposure.destination.symlink_to(other_page)

    summary, _ = get_venv_summary(man_page_exposure.venv_dir, new_install=True)

    assert summary.splitlines()[-1] == (
        f"    - {Path('man6/tool.6')} (symlink missing or pointing to unexpected location)"
    )


@pytest.mark.parametrize(
    "link_to_shared_page", [pytest.param(Path.hardlink_to, id="hardlink"), pytest.param(Path.symlink_to, id="symlink")]
)
def test_new_install_summary_reports_own_man_page(
    man_page_exposure: ManPageExposure, shared_man_page: Path, link_to_shared_page: Callable[[Path, Path], None]
) -> None:
    link_to_shared_page(man_page_exposure.page, shared_man_page)
    man_page_exposure.destination.symlink_to(man_page_exposure.page)

    summary, _ = get_venv_summary(man_page_exposure.venv_dir, new_install=True)

    assert summary.splitlines()[-1] == f"    - {Path('man6/tool.6')}"


def test_new_install_summary_reports_dangling_man_page(man_page_exposure: ManPageExposure) -> None:
    man_page_exposure.destination.symlink_to(man_page_exposure.page)

    summary, _ = get_venv_summary(man_page_exposure.venv_dir, new_install=True)

    assert summary.splitlines()[-1] == (
        f"    - {Path('man6/tool.6')} (symlink missing or pointing to unexpected location)"
    )


def test_new_install_summary_reports_man_page_when_readlink_fails(
    man_page_exposure: ManPageExposure, mocker: MockerFixture
) -> None:
    man_page_exposure.page.touch()
    man_page_exposure.destination.symlink_to(man_page_exposure.page)
    mocker.patch.object(Path, "readlink", autospec=True, side_effect=FileNotFoundError)

    summary, _ = get_venv_summary(man_page_exposure.venv_dir, new_install=True)

    assert summary.splitlines()[-1] == (
        f"    - {Path('man6/tool.6')} (symlink missing or pointing to unexpected location)"
    )


@pytest.fixture
def shared_man_page(tmp_path: Path) -> Path:
    (page := tmp_path / "cache" / "man6" / "tool.6").parent.mkdir(parents=True)
    page.touch()
    return page


@pytest.fixture
def man_page_exposure() -> ManPageExposure:
    (exposed_dir := CTX.man_dir / "man6").mkdir(parents=True, exist_ok=True)
    if not common.can_symlink(exposed_dir):
        pytest.skip("this directory does not allow symlinks")
    venv_dir = _write_summary_venv(CTX.venvs / "demo", None)
    (page := venv_dir / "share" / "man" / "man6" / "tool.6").parent.mkdir(parents=True)
    metadata = PipxMetadata(venv_dir)
    metadata.main_package = replace(
        metadata.main_package,
        resources=replace(metadata.main_package.resources, man_pages=[str(Path("man6/tool.6"))], man_paths=[page]),
    )
    metadata.write()
    return ManPageExposure(venv_dir=venv_dir, page=page, destination=exposed_dir / "tool.6")


@dataclass(frozen=True, slots=True, kw_only=True)
class ManPageExposure:
    venv_dir: Path
    page: Path
    destination: Path


@SKIP_IF_WINDOWS
def test_get_venv_summary_marks_standalone_interpreter_under_symlinked_home(tmp_path: Path) -> None:
    (real_home := tmp_path / "real-home").mkdir()
    CTX.home.parent.mkdir(parents=True, exist_ok=True)
    CTX.home.symlink_to(real_home, target_is_directory=True)
    source: Final[Path] = CTX.standalone_python_cachedir / "3.12" / "bin" / "python"
    source.parent.mkdir(parents=True)
    source.touch()

    summary, problems = get_venv_summary(_write_summary_venv(CTX.venvs / "demo", source))

    assert (problems.any_(), "(standalone)" in summary) == (False, True)


@pytest.mark.parametrize("target", [pytest.param("python", id="loop"), pytest.param("../system-python", id="external")])
@SKIP_IF_WINDOWS
def test_get_venv_summary_omits_standalone_for_unusable_or_external_link(target: str) -> None:
    cache: Final[Path] = CTX.standalone_python_cachedir
    cache.mkdir(parents=True)
    (cache.parent / "system-python").touch()
    (source := cache / "python").symlink_to(target)

    summary, problems = get_venv_summary(_write_summary_venv(CTX.venvs / "demo", source))

    assert (problems.any_(), "(standalone)" in summary) == (False, False)


@pytest.mark.parametrize(
    "make_failing_path",
    [
        pytest.param(lambda interpreter: interpreter, id="source-interpreter"),
        pytest.param(lambda _: CTX.standalone_python_cachedir, id="standalone-cache-dir"),
    ],
)
def test_get_venv_summary_handles_standalone_resolution_error(
    mocker: MockerFixture, make_failing_path: Callable[[Path], Path]
) -> None:
    interpreter: Final[Path] = CTX.standalone_python_cachedir / "3.12" / "bin" / "python"
    venv_dir: Final[Path] = _write_summary_venv(CTX.venvs / "demo", interpreter)
    failing_path: Final[Path] = make_failing_path(interpreter)
    original_resolve = Path.resolve

    def fail_for_target(path: Path, strict: bool = False) -> Path:
        if path == failing_path:
            raise OSError
        return original_resolve(path, strict=strict)

    mocker.patch.object(Path, "resolve", autospec=True, side_effect=fail_for_target)

    summary, problems = get_venv_summary(venv_dir)

    assert (problems.any_(), "(standalone)" in summary) == (False, False)
