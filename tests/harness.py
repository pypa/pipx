from __future__ import annotations

import json
import logging
import os
import re
import shutil
import stat
import subprocess
import sys
import sysconfig
import threading
import zipfile
from dataclasses import replace
from pathlib import Path
from typing import TYPE_CHECKING, Final, Protocol, TypedDict

import pytest
from packaging.utils import canonicalize_name

from package_info import PKG
from pipx.main import cli
from pipx.options import ExposureOptions
from pipx.paths import CTX
from pipx.pipx_metadata_file import JsonEncoderHandlesPath, PackageInfo, PackageResources, PipxMetadata
from pipx.util import get_venv_paths
from pipx.venv import Venv

if TYPE_CHECKING:
    from collections.abc import Callable

    from pytest_mock import MockerFixture

WIN: Final[bool] = sys.platform.startswith("win")

# mirrors scripts/test_packages_support.py: free-threaded builds seed a cache of cp3XXt wheels apart from the
# same-version GIL build's directory
PACKAGE_CACHE_DIR_NAME: Final[str] = (
    f"{sys.version_info[0]}.{sys.version_info[1]}{'t' if sysconfig.get_config_var('Py_GIL_DISABLED') else ''}"
)

# None stands for a venv from before pipx 0.15.0.0, which wrote no metadata file
PIPX_METADATA_LEGACY_VERSIONS: Final[list[str | None]] = [None, "0.1", "0.2", "0.3"]


class MakePylock(Protocol):
    def __call__(self, package: str, version: str, group: str | None = None) -> Path: ...


class LegacyPackageInfo(TypedDict):
    package: str
    package_or_url: str
    pip_args: list[str]
    include_dependencies: bool
    include_apps: bool
    apps: list[str]
    app_paths: list[str]
    apps_of_dependencies: list[str]
    app_paths_of_dependencies: dict[str, list[str]]
    man_pages: list[str]
    man_paths: list[str]
    man_pages_of_dependencies: list[str]
    man_paths_of_dependencies: dict[str, list[str]]
    package_version: str
    suffix: str
    pinned: bool


class LegacyMetadata(TypedDict):
    main_package: LegacyPackageInfo
    python_version: str
    source_interpreter: None
    venv_args: list[str]
    injected_packages: dict[str, LegacyPackageInfo]
    pipx_metadata_version: str


class CurrentMetadata(LegacyMetadata):
    backend: str


LEGACY_MAIN_PACKAGE: Final[LegacyPackageInfo] = {
    "package": "demo",
    "package_or_url": "demo",
    "pip_args": [],
    "include_dependencies": False,
    "include_apps": True,
    "apps": ["demo"],
    "app_paths": [],
    "apps_of_dependencies": [],
    "app_paths_of_dependencies": {},
    "man_pages": [],
    "man_paths": [],
    "man_pages_of_dependencies": [],
    "man_paths_of_dependencies": {},
    "package_version": "1.0",
    "suffix": "",
    "pinned": False,
}


def app_name(app: str) -> str:
    return f"{app}.exe" if WIN else app


def run_pipx_cli(pipx_args: list[str]) -> int:
    with pytest.MonkeyPatch.context() as monkeypatch:
        monkeypatch.setattr(sys, "argv", ["pipx", *pipx_args])
        return cli()


def pipx_subprocess_env() -> dict[str, str]:
    return os.environ | {
        "PIPX_BIN_DIR": str(CTX.bin_dir),
        "PIPX_HOME": str(CTX.home),
        "PIPX_MAN_DIR": str(CTX.man_dir),
        "PIPX_SHARED_LIBS": str(CTX.shared_libs),
    }


_UNWRAP_LOG_TEXT_PATTERN: Final[re.Pattern[str]] = re.compile(r"\n\s+")


def unwrap_log_text(log_text: str) -> str:
    # a captured log line starts with its severity, so a line opening with spaces continues a wrapped pipx message
    return _UNWRAP_LOG_TEXT_PATTERN.sub(" ", log_text)


def current_log_file() -> Path:
    log_file: Final[Path | None] = CTX.log_file
    assert log_file is not None
    return log_file


def mock_legacy_venv(venv_name: str, metadata_version: str | None = None) -> None:
    venv_dir: Final[Path] = CTX.venvs / canonicalize_name(venv_name)
    if metadata_version is None:
        (venv_dir / "pipx_metadata.json").unlink()
        return

    package_keys: Final[list[str]] = [
        "package",
        "package_or_url",
        "pip_args",
        "include_dependencies",
        "include_apps",
        "apps",
        "app_paths",
        "apps_of_dependencies",
        "app_paths_of_dependencies",
        "package_version",
        *(["suffix"] if metadata_version != "0.1" else []),
    ]
    metadata_keys: Final[list[str]] = [
        "main_package",
        "python_version",
        "venv_args",
        *(
            ["man_pages", "man_paths", "man_pages_of_dependencies", "man_paths_of_dependencies"]
            if metadata_version == "0.3"
            else []
        ),
    ]
    modern_metadata = PipxMetadata(venv_dir).to_dict()
    legacy_metadata = {
        **{key: modern_metadata.get(key) for key in metadata_keys},
        "injected_packages": {
            name: {key: package[key] for key in package_keys}
            for name, package in modern_metadata["injected_packages"].items()
        },
        "pipx_metadata_version": metadata_version,
    }
    # written the way PipxMetadata.write() does, which would stamp the current metadata version instead
    with (venv_dir / "pipx_metadata.json").open("w", encoding="utf-8") as pipx_metadata_fh:
        json.dump(legacy_metadata, pipx_metadata_fh, indent=4, sort_keys=True, cls=JsonEncoderHandlesPath)


def create_package_info_ref(
    venv_name: str,
    package_name: str,
    pipx_venvs_dir: Path,
    *,
    include_apps: bool = True,
    app_paths_of_dependencies: dict[str, list[Path]] | None = None,
) -> PackageInfo:
    package = PKG[package_name]
    man_pages: Final[list[str]] = package.get("man_pages", [])
    return PackageInfo(
        package=package_name,
        package_or_url=package["spec"],
        pip_args=[],
        exposure=ExposureOptions(include_apps=include_apps),
        resources=PackageResources(
            apps=package["apps"],
            app_paths=[pipx_venvs_dir / venv_name / ("Scripts" if WIN else "bin") / app for app in package["apps"]],
            apps_of_dependencies=package["apps_of_dependencies"],
            app_paths_of_dependencies=app_paths_of_dependencies or {},
            man_pages=man_pages,
            man_paths=[pipx_venvs_dir / venv_name / "share" / "man" / man_page for man_page in man_pages],
            man_pages_of_dependencies=package.get("man_pages_of_dependencies", []),
        ),
        package_version=package["spec"].split("==")[-1],
    )


def assert_package_metadata(test_metadata: PackageInfo, ref_metadata: PackageInfo) -> None:
    assert test_metadata.package_version
    assert isinstance(test_metadata.resources.apps, list)
    assert isinstance(test_metadata.resources.app_paths, list)
    assert _sorted_apps(test_metadata) == _sorted_apps(ref_metadata)


def _sorted_apps(package: PackageInfo) -> PackageInfo:
    # pipx records apps in no fixed order
    resources: Final[PackageResources] = package.resources
    return replace(
        package,
        resources=replace(
            resources,
            apps=sorted(resources.apps),
            app_paths=sorted(resources.app_paths),
            apps_of_dependencies=sorted(resources.apps_of_dependencies),
            app_paths_of_dependencies={
                key: sorted(value) for key, value in resources.app_paths_of_dependencies.items()
            },
        ),
    )


def drop_extra_app(project: Path) -> None:
    pyproject: Final[Path] = project / "pyproject.toml"
    pyproject.write_text(
        pyproject
        .read_text(encoding="utf-8")
        .replace('version = "0.1.0"', 'version = "0.2.0"')
        .replace('scripts.empty-project-extra = "empty_project.main:cli"\n', ""),
        encoding="utf-8",
    )


def remove_venv_interpreter(venv_name: str) -> None:
    _, venv_python_path, _ = get_venv_paths(CTX.venvs / venv_name)
    assert venv_python_path.is_file()
    venv_python_path.unlink()


SKIP_IF_WINDOWS: Final[pytest.MarkDecorator] = pytest.mark.skipif(WIN, reason="This behavior is undefined on Windows")


def local_git_spec(project: Path) -> str:
    git: Final[str | None] = shutil.which("git")
    assert git is not None
    config: Final[list[str]] = ["-c", "user.name=pipx tests", "-c", "user.email=pipx@example.invalid"]
    for command in (
        ["init", "--quiet", "--initial-branch", "pipx-test"],
        ["add", "."],
        [*config, "-c", "commit.gpgsign=false", "commit", "--quiet", "-m", "test fixture"],
    ):
        subprocess.run([git, *command], cwd=project, check=True)
    return f"git+{project.as_uri()}"


def write_wheel(
    directory: Path,
    name: str,
    version: str,
    requires: tuple[str, ...] = (),
    *,
    module_code: str = "",
    provides_extra: tuple[str, ...] = (),
    requires_python: str = "",
) -> Path:
    dist_info: Final[str] = f"{name}-{version}.dist-info"
    members: Final[dict[str, str]] = {
        f"{name}.py": f"{module_code}VERSION = {version!r}\n",
        f"{dist_info}/METADATA": "".join([
            f"Metadata-Version: 2.1\nName: {name}\nVersion: {version}\n",
            f"Requires-Python: {requires_python}\n" if requires_python else "",
            *(f"Requires-Dist: {requirement}\n" for requirement in requires),
            *(f"Provides-Extra: {extra}\n" for extra in provides_extra),
        ]),
        f"{dist_info}/WHEEL": "Wheel-Version: 1.0\nRoot-Is-Purelib: true\nTag: py3-none-any\n",
        f"{dist_info}/entry_points.txt": f"[console_scripts]\n{name} = {name}:VERSION\n",
    }
    directory.mkdir(parents=True, exist_ok=True)
    with zipfile.ZipFile(wheel := directory / f"{name}-{version}-py3-none-any.whl", "w") as archive:
        for member, content in members.items():
            archive.writestr(member, content)
        archive.writestr(
            f"{dist_info}/RECORD", "".join(f"{member},,\n" for member in [*members, f"{dist_info}/RECORD"])
        )
    return wheel


def write_dist_info(
    site_packages: Path, name: str, requires: list[str] | None = None, provides_extra: list[str] | None = None
) -> None:
    (dist_info := site_packages / f"{name}-1.0.dist-info").mkdir()
    (dist_info / "METADATA").write_text(
        "\n".join([
            f"Name: {name}",
            "Version: 1.0",
            *(f"Provides-Extra: {extra}" for extra in provides_extra or []),
            *(f"Requires-Dist: {requirement}" for requirement in requires or []),
        ]),
        encoding="utf-8",
    )


def module_version(venv_name: str) -> str:
    return subprocess.check_output(
        [Venv(CTX.venvs / venv_name).python_path, "-c", f"import {venv_name}; print({venv_name}.VERSION)"],
        text=True,
    ).strip()


def write_import_probe(venv_dir: Path, value: str) -> None:
    (package := venv_dir / "running_probe").mkdir(exist_ok=True)
    (package / "__init__.py").touch()
    (package / "late.py").write_text(f"VALUE = {value!r}\n", encoding="utf-8")


def file_or_symlink(path: Path) -> bool:
    # exists() is false for a broken symlink
    return path.exists() or path.is_symlink()


def wait_for_log(caplog: pytest.LogCaptureFixture, text: str) -> None:
    logged: Final[threading.Event] = threading.Event()
    handler: Final[logging.Handler] = _SetOnLogMatch(text, logged)
    logging.getLogger().addHandler(handler)
    try:
        assert any(text in message for message in caplog.messages) or logged.wait(timeout=5)
    finally:
        logging.getLogger().removeHandler(handler)


class _SetOnLogMatch(logging.Handler):
    def __init__(self, text: str, logged: threading.Event) -> None:
        super().__init__()
        self._text = text
        self._logged = logged

    def emit(self, record: logging.LogRecord) -> None:
        if self._text in record.getMessage():
            self._logged.set()


def own_primary_group(  # one keyword per way a group stops being private
    mocker: MockerFixture,
    gid: int,
    *,
    name: str = "me",
    members: tuple[str, ...] = (),
    shared: bool = False,
    supplementary: bool = False,
    other_name: str = "alice",
    grouplist_error: UnicodeEncodeError | ValueError | None = None,
    nsswitch: str | None = "passwd: files systemd\ngroup: files systemd\n",
) -> None:
    import grp  # ruff:ignore[import-outside-top-level]  # only available on POSIX
    import pwd  # ruff:ignore[import-outside-top-level]  # only available on POSIX

    account: Final[pwd.struct_passwd] = pwd.struct_passwd(("me", "x", os.geteuid(), gid, "", "/", "/bin/sh"))
    other_gid: Final[int] = gid if shared else gid + 1
    other: Final[pwd.struct_passwd] = pwd.struct_passwd((
        other_name,
        "x",
        os.geteuid() + 1,
        other_gid,
        "",
        "/",
        "/bin/sh",
    ))
    mocker.patch("pwd.getpwuid", return_value=account, autospec=True)
    mocker.patch("pwd.getpwall", return_value=[account, other], autospec=True)
    mocker.patch("grp.getgrgid", return_value=grp.struct_group((name, "x", gid, list(members))), autospec=True)

    def login_groups(user: str, base: int) -> list[int]:
        if grouplist_error is not None:
            raise grouplist_error
        # the current account is always in its own group, so a lookup that does not skip it refuses every group
        return [base, gid] if user == "me" or (user == other_name and supplementary) else [base]

    mocker.patch("os.getgrouplist", autospec=True, side_effect=login_groups)

    def read_nsswitch(path: Path, encoding: str | None = None) -> str:
        if path != Path("/etc/nsswitch.conf"):
            with path.open(encoding=encoding) as stream:
                return stream.read()
        if nsswitch is None:
            raise FileNotFoundError(path)
        return nsswitch

    mocker.patch.object(Path, "read_text", autospec=True, side_effect=read_nsswitch)


def fake_parent(  # one keyword per stat field a platform sets on a parent directory
    mocker: MockerFixture,
    monkeypatch: pytest.MonkeyPatch,
    parent: Path,
    *,
    android: bool,
    uid: int,
    gid: int,
    mode: int,
) -> None:
    if android:
        monkeypatch.setattr(sys, "getandroidapilevel", lambda: 24, raising=False)
    else:
        monkeypatch.delattr(sys, "getandroidapilevel", raising=False)
    lstat = Path.lstat

    def status(path: Path) -> os.stat_result:
        found: Final[os.stat_result] = lstat(path)
        if path != parent:
            safe_mode = found.st_mode & ~(stat.S_IWGRP | stat.S_IWOTH)
            return os.stat_result((safe_mode, *found[1 : stat.ST_UID], 0, *found[stat.ST_UID + 1 :]))
        return os.stat_result((stat.S_IFDIR | mode, *found[1 : stat.ST_UID], uid, gid, *found[stat.ST_GID + 1 :]))

    mocker.patch.object(Path, "lstat", autospec=True, side_effect=status)
    # an Android app ID, so no faked owner is the current account
    mocker.patch("os.geteuid", autospec=True, return_value=10123)


REFUSED_SYSTEM_PARENTS: Final[pytest.MarkDecorator] = pytest.mark.parametrize(
    ("android", "uid", "gid", "mode"),
    [
        pytest.param(True, 1000, 1000, 0o777, id="android-public-write"),
        pytest.param(True, 10200, 1000, 0o771, id="android-another-owner"),
        pytest.param(True, 1000, 10200, 0o771, id="android-another-group"),
        pytest.param(False, 1000, 0, 0o711, id="elsewhere-owner"),
        pytest.param(False, 0, 1000, 0o771, id="elsewhere-group"),
    ],
)
ONLY_LINUX: Final[pytest.MarkDecorator] = pytest.mark.skipif(
    sys.platform != "linux", reason="pipx trusts a per-user group only on Linux"
)


def hold_first_venv_until_others_start(
    before_venv_subprocess: Callable[[Path, Callable[[], None]], None], venv_names: list[str]
) -> None:
    others_started: Final[dict[str, threading.Event]] = {name: threading.Event() for name in venv_names[1:]}
    for name, started in others_started.items():
        before_venv_subprocess(CTX.venvs / name, started.set)

    def hold() -> None:
        assert all(started.wait(timeout=5) for started in others_started.values())

    before_venv_subprocess(CTX.venvs / venv_names[0], hold)


__all__ = [
    "LEGACY_MAIN_PACKAGE",
    "ONLY_LINUX",
    "PACKAGE_CACHE_DIR_NAME",
    "PIPX_METADATA_LEGACY_VERSIONS",
    "SKIP_IF_WINDOWS",
    "WIN",
    "CurrentMetadata",
    "LegacyMetadata",
    "LegacyPackageInfo",
    "MakePylock",
    "app_name",
    "assert_package_metadata",
    "create_package_info_ref",
    "current_log_file",
    "drop_extra_app",
    "file_or_symlink",
    "hold_first_venv_until_others_start",
    "local_git_spec",
    "mock_legacy_venv",
    "module_version",
    "own_primary_group",
    "pipx_subprocess_env",
    "remove_venv_interpreter",
    "run_pipx_cli",
    "unwrap_log_text",
    "wait_for_log",
    "write_dist_info",
    "write_import_probe",
    "write_wheel",
]
