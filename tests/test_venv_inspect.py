from __future__ import annotations

import base64
import hashlib
import json
import os
import sys
from operator import attrgetter
from pathlib import Path
from typing import TYPE_CHECKING, Final

import pytest
from packaging.utils import canonicalize_name

from harness import SKIP_IF_WINDOWS, write_dist_info
from pipx import venv_inspect
from pipx.util import PipxError
from pipx.venv_inspect import list_not_required_packages

if TYPE_CHECKING:
    from collections.abc import Callable, Mapping

    from pytest_mock import MockerFixture, SpyType

    from pipx.pipx_metadata_file import PackageResources

    AppPaths = Callable[[PackageResources], list[Path]]


def test_fetch_info_in_venv_returns_tuple() -> None:
    assert type(venv_inspect.fetch_info_in_venv(Path(sys.executable))) is tuple


def test_inspect_venv_indexes_distribution_names_once(
    tmp_path: Path, venv_sys_path: list[str], mocker: MockerFixture
) -> None:
    site_packages: Final[Path] = tmp_path / "site-packages"
    _write_dist_info(site_packages, "Root_Package", ("dependency-package",))
    _write_dist_info(site_packages, "Dependency_Package")
    (nameless_dist_info := site_packages / "nameless-1.0.dist-info").mkdir()
    (nameless_dist_info / "METADATA").write_text("Version: 1.0\n", encoding="utf-8")
    venv_sys_path.append(str(site_packages))
    canonicalize: Final[SpyType] = mocker.spy(venv_inspect, "canonicalize_name")

    result: Final[venv_inspect.VenvMetadata] = venv_inspect.inspect_venv(
        "root-package", set(), tmp_path / "bin", tmp_path / "python", tmp_path / "man"
    )

    canonicalized: Final[list[str]] = [call.args[0] for call in canonicalize.call_args_list]
    assert (result.package_version, canonicalized.count("Root_Package"), canonicalized.count("Dependency_Package")) == (
        "1.0",
        1,
        1,
    )


def _write_dist_info(site_packages: Path, name: str, requirements: tuple[str, ...] = ()) -> None:
    (dist_info := site_packages / f"{canonicalize_name(name)}-1.0.dist-info").mkdir(parents=True)
    metadata: Final[list[str]] = [f"Name: {name}", "Version: 1.0"]
    metadata.extend(f"Requires-Dist: {requirement}" for requirement in requirements)
    (dist_info / "METADATA").write_text("\n".join(metadata), encoding="utf-8")


@pytest.mark.parametrize(
    ("owner", "app_paths"),
    [
        pytest.param("root", attrgetter("app_paths"), id="app-of-package"),
        pytest.param("helper", lambda found: found.app_paths_of_dependencies["helper"], id="app-of-dependency"),
    ],
)
def test_inspect_venv_skips_windows_companions_of_another_distribution(
    tmp_path: Path, venv_sys_path: list[str], mocker: MockerFixture, owner: str, app_paths: AppPaths
) -> None:
    mocker.patch.object(venv_inspect, "WINDOWS", new=True)
    site_packages: Final[Path] = tmp_path / "site-packages"
    _write_dist_info(site_packages, "root", ("helper", "other"))
    _write_dist_info(site_packages, "helper")
    _write_dist_info(site_packages, "other")
    (bin_path := tmp_path / "bin").mkdir()
    for dist_name, files in ((owner, ("tool.exe",)), ("other", ("tool-script.py", "tool.exe.manifest"))):
        for file in files:
            (bin_path / file).touch()
        record: str = "".join(f"../bin/{file},,\n" for file in files)
        (site_packages / f"{dist_name}-1.0.dist-info" / "RECORD").write_text(record, encoding="utf-8")
    venv_sys_path.append(str(site_packages))

    found: Final[venv_inspect.VenvMetadata] = venv_inspect.inspect_venv(
        "root", set(), bin_path, tmp_path / "python", tmp_path / "man"
    )

    assert app_paths(found.resources) == [bin_path / "tool.exe"]


def test_inspect_venv_keeps_windows_companions_without_record(
    tmp_path: Path, venv_sys_path: list[str], mocker: MockerFixture
) -> None:
    mocker.patch.object(venv_inspect, "WINDOWS", new=True)
    (egg_info := tmp_path / "site-packages" / "root.egg-info").mkdir(parents=True)
    (egg_info / "PKG-INFO").write_text("Name: root\nVersion: 1.0\n", encoding="utf-8")
    (egg_info / "entry_points.txt").write_text(
        "[console_scripts]\ntool = tool:main\nscript.cmd = tool:main\n", encoding="utf-8"
    )
    (bin_path := tmp_path / "bin").mkdir()
    for file in ("tool.exe", "tool-script.py", "tool.exe.manifest", "script.cmd", "script-script.py"):
        (bin_path / file).touch()
    venv_sys_path.append(str(tmp_path / "site-packages"))

    found: Final[venv_inspect.VenvMetadata] = venv_inspect.inspect_venv(
        "root", set(), bin_path, tmp_path / "python", tmp_path / "man"
    )

    assert found.resources.app_paths == [
        bin_path / name for name in ("script.cmd", "tool.exe", "tool-script.py", "tool.exe.manifest")
    ]


def test_inspect_venv_uses_windows_companions_from_wheel_record(
    tmp_path: Path, venv_sys_path: list[str], mocker: MockerFixture
) -> None:
    mocker.patch.object(venv_inspect, "WINDOWS", new=True)
    site_packages: Final[Path] = tmp_path / "site-packages"
    _write_dist_info(site_packages, "root")
    (site_packages / "root-1.0.dist-info" / "RECORD").write_text(
        "../bin/tool.exe,,\n../bin/tool-script.py,,\n", encoding="utf-8"
    )
    (bin_path := tmp_path / "bin").mkdir()
    for name in ("tool.exe", "tool-script.py", "tool.exe.manifest"):
        (bin_path / name).touch()
    venv_sys_path.append(str(site_packages))

    found: Final[venv_inspect.VenvMetadata] = venv_inspect.inspect_venv(
        "root", set(), bin_path, tmp_path / "python", tmp_path / "man"
    )

    assert found.resources.app_paths == [bin_path / "tool-script.py", bin_path / "tool.exe"]


@pytest.fixture
def venv_sys_path(mocker: MockerFixture) -> list[str]:
    sys_path: Final[list[str]] = []
    mocker.patch.object(
        venv_inspect,
        "fetch_info_in_venv",
        autospec=True,
        return_value=(sys_path, {"python_full_version": "3.10.0"}, "3.10.0"),
    )
    return sys_path


@pytest.mark.parametrize(
    "name",
    [
        pytest.param("-t/some/dir", id="target-option"),
        pytest.param("-rdrop", id="requirement-option"),
        pytest.param("../escape", id="path"),
        pytest.param("a b", id="space"),
    ],
)
def test_not_required_packages_skips_invalid_distribution_names(tmp_path: Path, name: str) -> None:
    _write_dist_info(tmp_path, "top-package")
    (egg_info := tmp_path / "extra.egg-info").mkdir()
    (egg_info / "PKG-INFO").write_text(f"Name: {name}\nVersion: 1.0\n", encoding="utf-8")

    assert venv_inspect.not_required_packages([str(tmp_path)], {}) == {"top-package"}


@pytest.mark.parametrize(
    "requirement",
    [
        pytest.param('child-package>=1; extra == "cli"', id="only-the-extra"),
        pytest.param('child-package>=1; extra != "cli"', id="all-but-the-extra"),
    ],
)
def test_list_not_required_packages_treats_extra_dependencies_as_required(
    site_packages: Path, tmp_path: Path, requirement: str
) -> None:
    # child-package is required through a marker on top-package's declared extra, so it stays required while
    # top-package is installed
    write_dist_info(site_packages, "top-package", [requirement], provides_extra=["cli"])
    write_dist_info(site_packages, "child-package")

    assert list_not_required_packages(tmp_path / "bin" / "python") == {"top-package"}


@pytest.mark.parametrize(
    ("requirements", "expected"),
    [
        pytest.param([], {"top-package", "other"}, id="only-self"),
        pytest.param(["Top.Package"], {"other"}, id="also-required-by-another-package"),
    ],
)
def test_not_required_packages_ignores_self_referential_extra(
    tmp_path: Path, requirements: list[str], expected: set[str]
) -> None:
    write_dist_info(
        tmp_path,
        "Top_Package",
        ['child-package>=1; extra == "cli"', 'top-package[cli]; extra == "all"'],
        provides_extra=["cli", "all"],
    )
    write_dist_info(tmp_path, "child-package")
    write_dist_info(tmp_path, "other", requirements)

    assert venv_inspect.not_required_packages([str(tmp_path)], {}) == expected


def test_not_required_packages_ignores_shadowed_distribution(tmp_path: Path) -> None:
    (primary := tmp_path / "venv-site").mkdir()
    (shadowed := tmp_path / "system-site").mkdir()
    write_dist_info(primary, "top-package")
    write_dist_info(shadowed, "Top_Package", ["old-dep"])
    write_dist_info(shadowed, "old-dep")

    assert venv_inspect.not_required_packages([str(primary), str(shadowed)], {}) == {"top-package", "old-dep"}


def test_inspect_venv_refreshes_distribution_paths(tmp_path: Path, venv_sys_path: list[str]) -> None:
    site_packages: Final[Path] = tmp_path / "site-packages"
    _write_dist_info(site_packages, "root-package")
    venv_sys_path.append(str(site_packages))
    args: Final[tuple[str, set[str], Path, Path, Path]] = (
        "root-package",
        set(),
        tmp_path / "bin",
        tmp_path / "python",
        tmp_path / "man",
    )

    assert venv_inspect.inspect_venv(*args).package_version == "1.0"

    site_packages_stat: Final[os.stat_result] = site_packages.stat()
    _write_dist_info(site_packages, "dependency-package")
    (site_packages / "root-package-1.0.dist-info" / "METADATA").write_text(
        "Name: root-package\nVersion: 1.0\nRequires-Dist: dependency-package\n",
        encoding="utf-8",
    )
    os.utime(site_packages, ns=(site_packages_stat.st_atime_ns, site_packages_stat.st_mtime_ns))

    assert venv_inspect.inspect_venv(*args).package_version == "1.0"


def test_inspect_venv_reads_first_record_of_a_name_on_sys_path(tmp_path: Path, venv_sys_path: list[str]) -> None:
    site_packages: Final[Path] = tmp_path / "site-packages"
    _write_dist_info(site_packages, "root-package")
    later: Final[Path] = tmp_path / "base-site-packages" / "root_package-99.dist-info"
    later.mkdir(parents=True)
    (later / "METADATA").write_text("Name: root-package\nVersion: 99\n", encoding="utf-8")
    venv_sys_path.extend([str(site_packages), str(later.parent)])

    result: Final[venv_inspect.VenvMetadata] = venv_inspect.inspect_venv(
        "root-package", set(), tmp_path / "bin", tmp_path / "python", tmp_path / "man"
    )

    assert result.package_version == "1.0"


@pytest.mark.parametrize(
    ("source", "expected"),
    [
        pytest.param("man/inside.1", [str(Path("man1") / "inside.1")], id="inside"),
        pytest.param("{outside}", [], id="absolute-outside"),
        pytest.param("../outside.1", [], id="parent-outside"),
    ],
)
def test_inspect_venv_copies_editable_man_pages_only_from_the_project(
    editable_project: Path, source: str, expected: list[str]
) -> None:
    assert (
        _inspect_editable_man_pages(editable_project, source.format(outside=editable_project.parent / "outside.1"))
        == expected
    )


def _inspect_editable_man_pages(project: Path, source: str) -> list[str]:
    (project / "setup.cfg").write_text(f"[options.data_files]\nshare/man/man1 =\n    {source}\n", encoding="utf-8")
    return _man_pages_of_project(project)


def _man_pages_of_project(project: Path) -> list[str]:
    venv: Final[Path] = project.parent
    return venv_inspect.inspect_venv(
        "root-package", set(), venv / "bin", venv / "python", venv / "share" / "man"
    ).resources.man_pages


@pytest.fixture
def editable_project(root_package_venv: Path) -> Path:
    project: Final[Path] = root_package_venv / "project"
    (project / "man").mkdir(parents=True)
    (project / "man" / "inside.1").touch()
    (root_package_venv / "outside.1").touch()
    _write_root_metadata(
        root_package_venv, {"direct_url.json": json.dumps({"url": project.as_uri(), "dir_info": {"editable": True}})}
    )
    return project


def _write_root_metadata(venv: Path, files: Mapping[str, str]) -> None:
    for name, content in files.items():
        (venv / "lib" / "site-packages" / "root-package-1.0.dist-info" / name).write_text(content, encoding="utf-8")


@pytest.fixture
def root_package_venv(tmp_path: Path, venv_sys_path: list[str]) -> Path:
    site_packages: Final[Path] = tmp_path / "lib" / "site-packages"
    _write_dist_info(site_packages, "root-package")
    (tmp_path / "bin").mkdir()
    venv_sys_path.append(str(site_packages))
    return tmp_path


@SKIP_IF_WINDOWS
@pytest.mark.parametrize(
    "target",
    [
        pytest.param("../../outside.1", id="out-of-the-project"),
        pytest.param("link.1", id="symlink-loop"),
    ],
)
def test_inspect_venv_skips_editable_man_page_symlink(editable_project: Path, target: str) -> None:
    (editable_project / "man" / "link.1").symlink_to(target)

    assert _inspect_editable_man_pages(editable_project, "man/link.1") == []


@pytest.mark.parametrize(
    ("file_name", "content"),
    [
        pytest.param(
            "pyproject.toml",
            b'[tool.setuptools.data-files]\n"share/man/man1" = ["man/undecodable.1"]\n# name \xe9\n',
            id="pyproject",
        ),
        pytest.param(
            "setup.cfg",
            b"[options.data_files]\nshare/man/man1 =\n    man/undecodable.1\n# name \xe9\n",
            id="setup-cfg",
        ),
    ],
)
def test_inspect_venv_skips_editable_project_file_that_is_not_utf8(
    editable_project: Path, file_name: str, content: bytes
) -> None:
    (editable_project / file_name).write_bytes(content)
    (editable_project / "man" / "undecodable.1").touch()
    (editable_project / "setup.py").write_text(
        'setup(data_files=[("share/man/man1", ["man/inside.1"])])\n', encoding="utf-8"
    )

    assert _man_pages_of_project(editable_project) == [str(Path("man1") / "inside.1")]


@pytest.mark.parametrize(
    ("root_requirements", "shared_requirements", "expected"),
    [
        pytest.param(("left", "right"), (), ["first-app", "second-app"], id="first-then-second"),
        pytest.param(("right", "left"), (), ["first-app", "second-app"], id="second-then-first"),
        pytest.param(("shared", "left", "right"), (), ["first-app", "second-app"], id="base-then-extras"),
        pytest.param(("left", "right"), ("root",), ["first-app", "second-app"], id="cycle-to-root"),
        pytest.param(
            ("left", "right", 'third-app; extra == "other"'),
            ("root[other]",),
            ["first-app", "second-app", "third-app"],
            id="cycle-enables-root-extra",
        ),
        pytest.param(("left",), ('third-app; extra != "first"',), ["first-app", "third-app"], id="base-beside-extra"),
    ],
)
def test_inspect_venv_follows_extras_of_revisited_dependency(
    extras_venv: Path, root_requirements: tuple[str, ...], shared_requirements: tuple[str, ...], expected: list[str]
) -> None:
    result: Final[venv_inspect.VenvMetadata] = _inspect_extras_venv(extras_venv, root_requirements, shared_requirements)

    assert sorted(result.resources.apps_of_dependencies) == expected


def _inspect_extras_venv(
    venv_root: Path, root_requirements: tuple[str, ...], shared_requirements: tuple[str, ...] = ()
) -> venv_inspect.VenvMetadata:
    _write_app(venv_root, "root", root_requirements)
    _write_dist_info(
        venv_root / "site-packages",
        "shared",
        ('first-app; extra == "first"', 'second-app; extra == "second"', *shared_requirements),
    )
    return venv_inspect.inspect_venv(
        "root", set(), venv_root / "bin", venv_root / "python", venv_root / "share" / "man"
    )


def _write_app(venv_root: Path, name: str, requirements: tuple[str, ...] = ()) -> None:
    site_packages: Final[Path] = venv_root / "site-packages"
    _write_dist_info(site_packages, name, requirements)
    (site_packages / f"{name}-1.0.dist-info" / "entry_points.txt").write_text(
        f"[console_scripts]\n{name} = app:main\n", encoding="utf-8"
    )
    (venv_root / "bin" / name).touch()


@pytest.fixture
def extras_venv(tmp_path: Path, venv_sys_path: list[str]) -> Path:
    site_packages: Final[Path] = tmp_path / "site-packages"
    (tmp_path / "bin").mkdir()
    _write_dist_info(site_packages, "left", ("shared[first]",))
    _write_dist_info(site_packages, "right", ("shared[second]",))
    for name in ("first-app", "second-app", "third-app"):
        _write_app(tmp_path, name)
    for resource in ("man/man1/second-app.1", "bash-completion/completions/second-app"):
        (resource_path := tmp_path / "share" / resource).parent.mkdir(parents=True)
        resource_path.touch()
    (site_packages / "second-app-1.0.dist-info" / "RECORD").write_text(
        "second-app-1.0.dist-info/entry_points.txt,,\n../share/man/man1/second-app.1,,\n"
        "../share/bash-completion/completions/second-app,,\n",
        encoding="utf-8",
    )
    venv_sys_path.append(str(site_packages))
    return tmp_path


def test_inspect_venv_rejects_a_pin_outside_the_required_range(extras_venv: Path) -> None:
    _write_app(extras_venv, "root", ("first-app>=1",))

    with pytest.raises(PipxError, match=r"Cannot pin first-app at 0\.5: root requires >=1"):
        venv_inspect.inspect_venv(
            "root",
            set(),
            extras_venv / "bin",
            extras_venv / "python",
            extras_venv / "share" / "man",
            pin_versions={"first-app": "0.5"},
        )


def test_inspect_venv_reports_a_missing_transitive_dependency(extras_venv: Path) -> None:
    with pytest.raises(PipxError, match="cannot find package 'missing' metadata"):
        _inspect_extras_venv(extras_venv, ("left",), ("missing",))


def test_inspect_venv_exposes_resources_of_revisited_dependency_extra(extras_venv: Path) -> None:
    result: Final[venv_inspect.VenvMetadata] = _inspect_extras_venv(extras_venv, ("left", "right"))

    assert (result.resources.man_paths_of_dependencies, result.resources.completion_paths_of_dependencies) == (
        {"second-app": [extras_venv / "share" / "man" / "man1" / "second-app.1"]},
        {"second-app": [extras_venv / "share" / "bash-completion" / "completions" / "second-app"]},
    )


@pytest.mark.parametrize(
    ("metadata_files", "expected"),
    [
        pytest.param({"installed-files.txt": "../../bin/other\n"}, ["other"], id="installed-files-only"),
        pytest.param(
            {"installed-files.txt": "../../bin/other\n", "RECORD": "root_package/__init__.py,,\n"},
            [],
            id="installed-files-beside-record",
        ),
    ],
)
def test_inspect_venv_reads_installed_files_only_without_record(
    other_app_venv: Path, metadata_files: dict[str, str], expected: list[str]
) -> None:
    _write_root_metadata(other_app_venv, metadata_files)

    assert _inspect_root_package(other_app_venv).resources.apps == expected


def _inspect_root_package(venv: Path) -> venv_inspect.VenvMetadata:
    return venv_inspect.inspect_venv("root-package", set(), venv / "bin", venv / "python", venv / "man")


@pytest.fixture
def other_app_venv(root_package_venv: Path) -> Path:
    (root_package_venv / "bin" / "other").touch()
    return root_package_venv


@SKIP_IF_WINDOWS
def test_inspect_venv_skips_installed_files_entry_in_a_symlink_loop(other_app_venv: Path) -> None:
    _write_root_metadata(other_app_venv, {"installed-files.txt": "loop\n../../bin/other\n"})
    (loop := other_app_venv / "lib" / "site-packages" / "loop").symlink_to(loop)

    assert _inspect_root_package(other_app_venv).resources.apps == ["other"]


@pytest.mark.parametrize(
    ("metadata_files", "expected"),
    [
        pytest.param({}, ["planted"], id="legacy-without-record"),
        pytest.param(
            {"RECORD": "root-package-1.0.dist-info/entry_points.txt,,\n"}, ["planted"], id="record-lists-entry-points"
        ),
        pytest.param({"RECORD": "root_package/__init__.py,,\n"}, [], id="record-without-entry-points"),
    ],
)
def test_inspect_venv_reads_entry_points_only_when_record_lists_them(
    root_package_venv: Path, metadata_files: dict[str, str], expected: list[str]
) -> None:
    _write_root_metadata(
        root_package_venv, {"entry_points.txt": "[console_scripts]\nplanted = helper:main\n", **metadata_files}
    )
    (root_package_venv / "bin" / "planted").touch()

    assert _inspect_root_package(root_package_venv).resources.apps == expected


@pytest.mark.parametrize(
    ("recorded_name", "expected"),
    [pytest.param("demo", ["demo"], id="matching"), pytest.param("previous", [], id="changed")],
)
def test_inspect_venv_checks_the_recorded_entry_points_digest(
    root_package_venv: Path, recorded_name: str, expected: list[str]
) -> None:
    recorded: Final[bytes] = f"[console_scripts]{os.linesep}{recorded_name} = example:main{os.linesep}".encode()
    digest: Final[str] = base64.urlsafe_b64encode(hashlib.sha256(recorded).digest()).rstrip(b"=").decode("ascii")
    _write_root_metadata(
        root_package_venv,
        {
            "entry_points.txt": "[console_scripts]\ndemo = example:main\n",
            "RECORD": f"root-package-1.0.dist-info/entry_points.txt,sha256={digest},{len(recorded)}\n",
        },
    )
    (root_package_venv / "bin" / "demo").touch()

    assert _inspect_root_package(root_package_venv).resources.apps == expected


def test_inspect_venv_ignores_resources_named_with_non_printable_characters(root_package_venv: Path) -> None:
    sections: Final[tuple[str, str, str]] = ("bin", "share/man/man1", "share/bash-completion/completions")
    name: Final[str] = "demo\u200b"
    _write_root_metadata(
        root_package_venv,
        {
            "entry_points.txt": f"[console_scripts]\napp = root:main\n{name} = root:main\n",
            "RECORD": "root-package-1.0.dist-info/entry_points.txt,,\n"
            + "".join(f"../../{section}/app,,\n../../{section}/{name},,\n" for section in sections),
        },
    )
    for section in sections:
        (root_package_venv / section).mkdir(parents=True, exist_ok=True)
        (root_package_venv / section / "app").touch()
        (root_package_venv / section / name).touch()

    resources = venv_inspect.inspect_venv(
        "root-package",
        set(),
        root_package_venv / "bin",
        root_package_venv / "python",
        root_package_venv / "share" / "man",
    ).resources

    assert (resources.apps, [Path(page) for page in resources.man_pages], [Path(c) for c in resources.completions]) == (
        ["app"],
        [Path("man1/app")],
        [Path("bash-completion/completions/app")],
    )


def test_inspect_venv_ignores_legacy_resource_named_with_non_printable_characters(other_app_venv: Path) -> None:
    name: Final[str] = "demo\u200b"
    (other_app_venv / "bin" / name).touch()
    _write_root_metadata(other_app_venv, {"installed-files.txt": f"../../bin/other\n../../bin/{name}\n"})

    assert _inspect_root_package(other_app_venv).resources.apps == ["other"]


def test_inspect_venv_ignores_editable_man_page_named_with_non_printable_characters(editable_project: Path) -> None:
    source: Final[str] = "man/demo\u200b.1"
    (editable_project / source).touch()

    assert _inspect_editable_man_pages(editable_project, source) == []


def test_inspect_venv_ignores_resources_that_name_no_file(root_package_venv: Path) -> None:
    sections: Final[tuple[str, str, str]] = ("bin", "share/man/man1", "share/bash-completion/completions")
    _write_root_metadata(
        root_package_venv,
        {
            "entry_points.txt": "[console_scripts]\napp = root:main\n.. = root:main\n../lib = root:main\n",
            "RECORD": "".join(f"../../{section}/{name},,\n" for section in sections for name in ("app", "..")),
        },
    )
    for section in sections:
        (root_package_venv / section).mkdir(parents=True, exist_ok=True)
        (root_package_venv / section / "app").touch()

    result: Final[venv_inspect.VenvMetadata] = venv_inspect.inspect_venv(
        "root-package",
        set(),
        root_package_venv / "bin",
        root_package_venv / "python",
        root_package_venv / "share" / "man",
    )

    assert (
        result.resources.apps,
        [Path(page) for page in result.resources.man_pages],
        [Path(c) for c in result.resources.completions],
    ) == (
        ["app"],
        [Path("man1/app")],
        [Path("bash-completion/completions/app")],
    )


def test_inspect_venv_ignores_empty_and_dot_record_paths(root_package_venv: Path) -> None:
    _write_root_metadata(root_package_venv, {"RECORD": ",,\n.,,\n../../bin/app,,\n"})
    (root_package_venv / "bin" / "app").touch()

    assert _inspect_root_package(root_package_venv).resources.apps == ["app"]


@pytest.mark.parametrize(
    "payload",
    [pytest.param("[]", id="list"), pytest.param("null", id="null"), pytest.param('"text"', id="string")],
)
def test_inspect_venv_ignores_non_object_direct_url(root_package_venv: Path, payload: str) -> None:
    _write_root_metadata(root_package_venv, {"direct_url.json": payload})

    assert _inspect_root_package(root_package_venv).resources.man_pages == []


@pytest.mark.parametrize("host", [pytest.param("localhost", id="lowercase"), pytest.param("LOCALHOST", id="uppercase")])
def test_inspect_venv_finds_editable_man_pages_from_localhost_file_uri(
    root_package_venv: Path, editable_project: Path, host: str
) -> None:
    localhost_uri: Final[str] = editable_project.as_uri().replace("file://", f"file://{host}", 1)
    _write_root_metadata(
        root_package_venv, {"direct_url.json": json.dumps({"url": localhost_uri, "dir_info": {"editable": True}})}
    )

    assert _inspect_editable_man_pages(editable_project, "man/inside.1") == [str(Path("man1") / "inside.1")]


@pytest.mark.parametrize(
    "pyproject",
    [
        pytest.param("tool = true\n", id="non-table-tool"),
        pytest.param('[tool]\nsetuptools = "none"\n', id="non-table-setuptools"),
    ],
)
def test_inspect_venv_ignores_non_table_pyproject_sections(editable_project: Path, pyproject: str) -> None:
    (editable_project / "pyproject.toml").write_text(pyproject, encoding="utf-8")
    (editable_project / "setup.py").write_text(
        'setup(data_files=[("share/man/man1", ["man/inside.1"])])\n', encoding="utf-8"
    )

    assert _man_pages_of_project(editable_project) == [str(Path("man1") / "inside.1")]
