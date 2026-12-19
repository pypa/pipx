from __future__ import annotations

import contextlib
import json
import os
import platform
import shutil
import stat
import subprocess
import sys
from pathlib import Path
from typing import TYPE_CHECKING, Final, NamedTuple
from venv import EnvBuilder

import pytest

from harness import LEGACY_MAIN_PACKAGE, ONLY_LINUX, SKIP_IF_WINDOWS, CurrentMetadata, own_primary_group, run_pipx_cli
from package_info import PKG
from pipx.backends import UV, Backend
from pipx.constants import PIPX_SHARED_PTH
from pipx.options import BackendOptions, ExposureOptions
from pipx.paths import CTX
from pipx.pipx_metadata_file import PIPX_INFO_FILENAME, PipxMetadata
from pipx.redact import redact_url_credentials
from pipx.util import InstalledNameMismatchError, PipxError, get_venv_paths
from pipx.venv import Venv, VenvContainer, require_trusted_venv_python, reset_backend_override_warnings

if TYPE_CHECKING:
    from collections.abc import Callable

    from pytest_mock import MockerFixture, MockType

    from pipx.constants import ExitCode


@SKIP_IF_WINDOWS
def test_new_environment_lock_has_owner_only_permissions(tmp_path: Path) -> None:
    lock = VenvContainer(tmp_path).venv_lock(tmp_path / "demo")

    with lock:
        assert stat.S_IMODE(Path(lock.lock_file).stat().st_mode) == 0o600


@SKIP_IF_WINDOWS
def test_existing_environment_lock_is_made_private(tmp_path: Path) -> None:
    lock_file: Final[Path] = tmp_path / ".demo.lock"
    lock_file.touch(mode=0o644)

    with VenvContainer(tmp_path).venv_lock(tmp_path / "demo"):
        assert stat.S_IMODE(lock_file.stat().st_mode) == 0o600


@pytest.fixture
def venv_with_site_packages(tmp_path: Path, mocker: MockerFixture) -> _SitePackagesVenv:
    venv: Final[Venv] = Venv(tmp_path / "demo")
    venv.python_path.parent.mkdir(parents=True)
    venv.python_path.touch()
    purelib: Final[Path] = venv.root / "purelib"
    platlib: Final[Path] = venv.root / "platlib"

    purelib_demo: Final[Path] = purelib / "demo-1.0.dist-info"
    purelib_demo.mkdir(parents=True)
    (purelib_demo / "METADATA").write_text("Name: demo\nVersion: 1.0\n", encoding="utf-8")

    platlib_demo: Final[Path] = platlib / "demo2-1.0.dist-info"
    platlib_demo.mkdir(parents=True)
    (platlib_demo / "METADATA").write_text("Name: demo2\nVersion: 1.0\n", encoding="utf-8")

    run_probe: Final[MockType] = mocker.patch(
        "pipx.subprocess_runner._run_captured",
        autospec=True,
        return_value=subprocess.CompletedProcess(
            args=[], returncode=0, stdout=json.dumps([str(purelib), str(platlib)]), stderr=""
        ),
    )
    return _SitePackagesVenv(venv, (purelib_demo, platlib_demo), run_probe)


class _SitePackagesVenv(NamedTuple):
    venv: Venv
    site_packages: tuple[Path, Path]
    run_probe: MockType


def test_has_package(venv_with_site_packages: _SitePackagesVenv) -> None:
    venv, _, _ = venv_with_site_packages
    assert (venv.has_package("demo"), venv.has_package("demo2")) == (True, True)


@SKIP_IF_WINDOWS
@pytest.mark.parametrize(
    "location",
    [
        pytest.param(lambda path: path / "gone", id="missing"),
        pytest.param(lambda path: path, id="directory"),
        pytest.param(lambda path: Path(path.anchor), id="root"),
    ],
)
def test_unusable_interpreter_suggests_reinstall(tmp_path: Path, location: Callable[[Path], Path]) -> None:
    interpreter = location(tmp_path)
    with pytest.raises(PipxError) as error:
        require_trusted_venv_python(interpreter, "demo")

    assert error.value.raw_message == (
        f"demo: cannot trust the Python interpreter at {interpreter}. "
        "Run `pipx reinstall demo` with a trusted Python interpreter."
    )


@SKIP_IF_WINDOWS
def test_interpreter_link_loop_suggests_reinstall(tmp_path: Path) -> None:
    interpreter = tmp_path / "python"
    interpreter.symlink_to(interpreter)

    with pytest.raises(PipxError) as error:
        require_trusted_venv_python(interpreter, "demo")

    assert error.value.raw_message == (
        f"demo: cannot trust the Python interpreter at {interpreter}. "
        "Run `pipx reinstall demo` with a trusted Python interpreter."
    )


@SKIP_IF_WINDOWS
@pytest.mark.parametrize(
    ("uid", "detail"),
    [
        pytest.param(0, "The mode includes o+w (others).", id="root-owned"),
        pytest.param(201, "It belongs to user ID 201.", id="another-owner"),
    ],
)
def test_interpreter_permission_error_for_another_owner(
    tmp_path: Path, mocker: MockerFixture, uid: int, detail: str
) -> None:
    interpreter = tmp_path / "python"
    interpreter.touch()
    interpreter.chmod(0o707)
    lstat = Path.lstat

    def owner(path: Path) -> os.stat_result:
        status = lstat(path)
        return os.stat_result((*status[: stat.ST_UID], (uid if path == interpreter else 0), *status[stat.ST_UID + 1 :]))

    mocker.patch.object(Path, "lstat", autospec=True, side_effect=owner)
    mocker.patch("os.geteuid", autospec=True, return_value=501)

    with pytest.raises(PipxError) as error:
        require_trusted_venv_python(interpreter, "demo")

    assert error.value.raw_message == (
        f"demo: cannot trust the Python interpreter at {interpreter}. {detail} "
        "Run `pipx reinstall demo` with a trusted Python interpreter."
    )


@SKIP_IF_WINDOWS
def test_interpreter_probe_refuses_a_changeable_target(
    venv_with_site_packages: _SitePackagesVenv, tmp_path: Path
) -> None:
    venv, _, run_probe = venv_with_site_packages
    (target := tmp_path / "python").touch(mode=0o600)
    target.chmod(0o666)
    venv.python_path.unlink()
    venv.python_path.symlink_to(target)

    with pytest.raises(PipxError, match="cannot trust the Python interpreter"):
        Venv(venv.root).has_package("demo")

    run_probe.assert_not_called()


@SKIP_IF_WINDOWS
@pytest.mark.parametrize(
    ("mode", "admin_offset", "probe_count", "expected"),
    [
        pytest.param(0o775, 0, 1, contextlib.nullcontext(), id="macos-admin"),
        pytest.param(0o775, 1, 0, pytest.raises(PipxError, match="cannot trust"), id="other-group"),
        pytest.param(0o777, 0, 0, pytest.raises(PipxError, match="cannot trust"), id="public-write"),
    ],
)
def test_interpreter_probe_checks_macos_group_write(
    venv_with_site_packages: _SitePackagesVenv,
    tmp_path: Path,
    mocker: MockerFixture,
    mode: int,
    admin_offset: int,
    *,
    probe_count: int,
    expected: contextlib.AbstractContextManager[None] | pytest.RaisesExc[PipxError],
) -> None:
    from grp import struct_group  # ruff:ignore[import-outside-top-level]  # only available on POSIX

    venv, _, run_probe = venv_with_site_packages
    directory: Final[Path] = tmp_path / "python-installation"
    directory.mkdir()
    directory.chmod(mode)
    (target := directory / "python").touch(mode=0o700)
    venv.python_path.unlink()
    venv.python_path.symlink_to(target)
    mocker.patch("pipx.venv.MACOS", True)
    mocker.patch(
        "grp.getgrnam",
        return_value=struct_group(("admin", "", directory.stat().st_gid + admin_offset, [])),
        autospec=True,
    )

    with expected:
        assert Venv(venv.root).has_package("demo")
    assert run_probe.call_count == probe_count


@ONLY_LINUX
def test_interpreter_probe_trusts_a_per_user_group(
    venv_with_site_packages: _SitePackagesVenv, tmp_path: Path, mocker: MockerFixture
) -> None:
    venv, _, run_probe = venv_with_site_packages
    (directory := tmp_path / "python-installation").mkdir()
    directory.chmod(0o775)
    (target := directory / "python").touch(mode=0o700)
    venv.python_path.unlink()
    venv.python_path.symlink_to(target)
    own_primary_group(mocker, directory.stat().st_gid)

    assert Venv(venv.root).has_package("demo")
    run_probe.assert_called_once()


@SKIP_IF_WINDOWS
@pytest.mark.parametrize(
    ("mode", "admin_offset", "bits", "change"),
    [
        pytest.param(0o775, 1, "g+w (group ID {gid})", "g-w", id="group"),
        pytest.param(0o757, 1, "o+w (others)", "o-w", id="others"),
        pytest.param(0o777, 1, "g+w (group ID {gid}) and o+w (others)", "g-w,o-w", id="group-and-others"),
        pytest.param(0o777, 0, "o+w (others)", "o-w", id="trusted-admin-group"),
    ],
)
def test_interpreter_probe_checks_intermediate_link_locations(
    venv_with_site_packages: _SitePackagesVenv,
    tmp_path: Path,
    mocker: MockerFixture,
    mode: int,
    admin_offset: int,
    *,
    bits: str,
    change: str,
) -> None:
    from grp import struct_group  # ruff:ignore[import-outside-top-level]  # only available on POSIX

    venv, _, run_probe = venv_with_site_packages
    (target := tmp_path / "python").touch(mode=0o600)
    (directory := tmp_path / "shared directory").mkdir()
    directory.chmod(mode)
    gid = directory.stat().st_gid
    own_primary_group(mocker, gid, shared=True)
    mocker.patch("pipx.venv.MACOS", True)
    mocker.patch("grp.getgrnam", return_value=struct_group(("admin", "", gid + admin_offset, [])), autospec=True)
    (link := directory / "python").symlink_to(target)
    venv.python_path.unlink()
    venv.python_path.symlink_to(link)

    with pytest.raises(PipxError) as error:
        Venv(venv.root).has_package("demo")

    assert error.value.raw_message == (
        f"{venv.root.name}: cannot trust the Python interpreter at {directory}. "
        f"The mode includes {bits.format(gid=gid)}. Remove it with `chmod {change} '{directory}'`, "
        f"or run `pipx reinstall {venv.root.name}` with a trusted Python interpreter."
    )
    run_probe.assert_not_called()


def test_install_package_ignores_existing_local_source(
    venv_with_site_packages: _SitePackagesVenv, tmp_path: Path, mocker: MockerFixture
) -> None:
    venv, (existing, _), _ = venv_with_site_packages
    (venv.root / "pyvenv.cfg").touch()
    (source := tmp_path / "project").mkdir()
    (existing / "direct_url.json").write_text(json.dumps({"url": source.as_uri()}), encoding="utf-8")
    mocker.patch.object(venv.backend, "install", autospec=True, return_value=subprocess.CompletedProcess([], 0))
    mocker.patch(
        "pipx.venv_inspect.fetch_info_in_venv",
        autospec=True,
        return_value=([str(existing.parent)], {}, platform.python_version()),
    )

    with pytest.raises(PipxError, match="cannot find package 'missing' metadata"):
        venv.install_package("missing", str(source), [], exposure=ExposureOptions(), is_main_package=True)


def test_install_package_recovers_name_after_same_version_reinstall(
    venv_with_site_packages: _SitePackagesVenv, tmp_path: Path, mocker: MockerFixture
) -> None:
    venv, (existing, _), _ = venv_with_site_packages
    (venv.root / "pyvenv.cfg").touch()
    (source := tmp_path / "project").mkdir()
    (record := existing / "direct_url.json").write_text("{}", encoding="utf-8")

    def install(**_options: Path | list[str] | bool) -> subprocess.CompletedProcess[str]:
        record.write_text(json.dumps({"url": source.as_uri()}), encoding="utf-8")
        return subprocess.CompletedProcess([], 0)

    mocker.patch.object(venv.backend, "install", autospec=True, side_effect=install)
    mocker.patch("pipx.venv_inspect.fetch_info_in_venv", autospec=True, return_value=([], {}, "3.15"))

    with pytest.raises(InstalledNameMismatchError) as raised:
        venv.install_package("missing", str(source), [], exposure=ExposureOptions(), is_main_package=True)

    assert raised.value.installed_name == "demo"


@pytest.mark.parametrize(
    ("record", "metadata"),
    [
        pytest.param(b"{", b"Name: other\n", id="malformed-json"),
        pytest.param(b"[]", b"Name: other\n", id="unexpected-json-type"),
        pytest.param(b'{"url":"file://["}', b"Name: other\n", id="malformed-url"),
        pytest.param(b'{"url":"https://example.invalid"}', b"Name: other\n", id="remote-source"),
        pytest.param(b'{"url":"{source}"}', b"Name: two words\n", id="invalid-name"),
        pytest.param(b'{"url":"{source}"}', b"Name: different\n", id="different-name"),
        pytest.param(b'{"url":"{source}"}', b"Version: 1.0\n\n", id="missing-name"),
        pytest.param(b'{"url":"{source}"}', b"", id="empty-metadata"),
        pytest.param(b'{"url":"{source}"}', b"\xff", id="invalid-metadata-encoding"),
    ],
)
def test_install_package_ignores_invalid_local_source(
    venv_with_site_packages: _SitePackagesVenv, tmp_path: Path, mocker: MockerFixture, record: bytes, metadata: bytes
) -> None:
    venv, (existing, _), _ = venv_with_site_packages
    (venv.root / "pyvenv.cfg").touch()
    (source := tmp_path / "project").mkdir()

    def install(**_options: Path | list[str] | bool) -> subprocess.CompletedProcess[str]:
        (directory := existing.parent / "other-1.0.dist-info").mkdir()
        (directory / "direct_url.json").write_bytes(record.replace(b"{source}", source.as_uri().encode()))
        (directory / "METADATA").write_bytes(metadata)
        return subprocess.CompletedProcess([], 0)

    mocker.patch.object(venv.backend, "install", autospec=True, side_effect=install)
    mocker.patch("pipx.venv_inspect.fetch_info_in_venv", autospec=True, return_value=([], {}, "3.15"))

    with pytest.raises(PipxError, match="cannot find package 'missing' metadata"):
        venv.install_package("missing", str(source), [], exposure=ExposureOptions(), is_main_package=True)


def test_get_venv_paths_returns_tuple(tmp_path: Path) -> None:
    assert type(get_venv_paths(tmp_path)) is tuple


def test_has_app_caches_site_packages(venv_with_site_packages: _SitePackagesVenv) -> None:
    venv, (purelib_demo, _), run_probe = venv_with_site_packages
    (purelib_demo / "entry_points.txt").write_text("[pipx.run]\ndemo = demo:main\n", encoding="utf-8")

    assert (venv.has_app("demo", "demo"), venv.has_app("demo", "demo"), run_probe.call_count) == (True, True, 1)


def test_run_app_rejects_python_args_without_entry_point(
    venv_with_site_packages: _SitePackagesVenv,
) -> None:
    venv, _, _ = venv_with_site_packages

    with pytest.raises(PipxError, match="'demo' is not a Python entry point"):
        venv.run_app("demo", "demo", [], python_args=["-b"])


@pytest.mark.parametrize(
    "backend",
    [
        pytest.param("pip", id="pip"),
        pytest.param(
            "uv", id="uv", marks=pytest.mark.skipif(shutil.which("uv") is None, reason="uv binary not on PATH")
        ),
    ],
)
@pytest.mark.usefixtures("pipx_temp_env")
def test_install_records_the_venv_python_version(backend: str) -> None:
    assert not run_pipx_cli(["install", "--backend", backend, "pycowsay"])

    assert PipxMetadata(CTX.venvs / "pycowsay").python_version == f"Python {platform.python_version()}"


_CREDENTIALED_REQUIREMENT: Final[str] = "helper @ http://u:s3cr3ttok@127.0.0.1:9/helper-1.0-py3-none-any.whl"


def test_install_unmanaged_packages_error_hides_url_credentials(venv_failing_install: Venv) -> None:
    with pytest.raises(PipxError) as error:
        venv_failing_install.install_unmanaged_packages([_CREDENTIALED_REQUIREMENT], [], cooldown_days=None)

    assert (
        " ".join(str(error.value).split()) == f"Error installing {redact_url_credentials(_CREDENTIALED_REQUIREMENT)}."
    )


@pytest.fixture
def venv_failing_install(tmp_path: Path, mocker: MockerFixture) -> Venv:
    (root := tmp_path / "demo").mkdir()
    (root / "pyvenv.cfg").touch()
    venv: Final[Venv] = Venv(root)
    mocker.patch.object(venv.backend, "install", autospec=True, return_value=subprocess.CompletedProcess([], 1, "", ""))
    return venv


def test_install_unmanaged_packages_logs_without_url_credentials(
    venv_failing_install: Venv, caplog: pytest.LogCaptureFixture
) -> None:
    with caplog.at_level("INFO"), pytest.raises(PipxError):
        venv_failing_install.install_unmanaged_packages([_CREDENTIALED_REQUIREMENT], [], cooldown_days=None)

    assert f"Installing {redact_url_credentials(_CREDENTIALED_REQUIREMENT)}" in caplog.messages


@pytest.mark.usefixtures("pipx_temp_env")
def test_upgrade_legacy_environment_with_its_own_pip(tmp_path: Path, package_cache_dir: Path) -> None:
    EnvBuilder(with_pip=True).create(root := tmp_path / "standalone")
    venv = Venv(root, backend=BackendOptions(cli="pip"))
    old_wheel = next(package_cache_dir.glob("pip-26.1.2-*.whl"))
    subprocess.run([venv.python_path, "-m", "pip", "install", "--no-index", str(old_wheel)], check=True)

    shutil.copy(next(package_cache_dir.glob("pip-26.2.2-*.whl")), tmp_path)
    venv.upgrade_packaging_libraries(["--no-index", "--find-links", str(tmp_path)])

    version = subprocess.check_output(
        [venv.python_path, "-c", "from importlib.metadata import version; print(version('pip'))"], text=True
    )
    assert version.strip() == "26.2.2"


@pytest.mark.parametrize(
    "operation",
    [
        pytest.param(lambda venv: venv.list_installed_packages(), id="list"),
        pytest.param(lambda venv: venv.uninstall_packages("demo"), id="uninstall"),
        pytest.param(lambda venv: venv.run_pip_get_exit_code(["install", "demo"]), id="runpip"),
        pytest.param(
            lambda venv: venv.upgrade_package(
                "demo",
                "demo",
                [],
                exposure=ExposureOptions(),
                is_main_package=True,
                expected_apps=None,
                cooldown_days=None,
            ),
            id="upgrade",
        ),
    ],
)
def test_venv_without_pyvenv_cfg_refuses_installer(
    operation: Callable[[Venv], set[str] | ExitCode | None], tmp_path: Path, mocker: MockerFixture
) -> None:
    backend: Final[MockType] = mocker.create_autospec(Backend, instance=True)
    mocker.patch("pipx.venv.get_backend", autospec=True, return_value=backend)
    venv: Final[Venv] = Venv(tmp_path / "demo")

    with pytest.raises(PipxError, match=r"has no pyvenv\.cfg, so it is no longer a virtual environment"):
        operation(venv)

    assert backend.method_calls == []


@pytest.mark.usefixtures("pipx_temp_env")
def test_runpip_refuses_venv_without_pyvenv_cfg(capsys: pytest.CaptureFixture[str]) -> None:
    assert not run_pipx_cli(["install", "pycowsay"])
    # a wheel's data file can own pyvenv.cfg, and upgrading to a release without it deletes the file
    (CTX.venvs / "pycowsay" / "pyvenv.cfg").unlink()
    capsys.readouterr()

    assert (run_pipx_cli(["runpip", "pycowsay", "list"]), "pipx reinstall pycowsay" in capsys.readouterr().err) == (
        1,
        True,
    )


def test_backend_override_warning_dedups_per_venv(
    tmp_path: Path,
    caplog: pytest.LogCaptureFixture,
) -> None:
    # `upgrade-all --backend uv` over many pip-backed venvs would otherwise log a multi-line block per Venv
    (venv_dir := tmp_path / "demo").mkdir()
    metadata_payload: Final[CurrentMetadata] = {
        "main_package": LEGACY_MAIN_PACKAGE,
        "python_version": "3.12",
        "source_interpreter": None,
        "venv_args": [],
        "injected_packages": {},
        "backend": "pip",
        "pipx_metadata_version": "0.6",
    }
    (venv_dir / PIPX_INFO_FILENAME).write_text(json.dumps(metadata_payload))
    reset_backend_override_warnings()
    caplog.set_level("WARNING", logger="pipx.venv")

    Venv(venv_dir, backend=BackendOptions(cli="uv"))
    Venv(venv_dir, backend=BackendOptions(cli="uv"))
    Venv(venv_dir, backend=BackendOptions(cli="uv"))

    assert len([rec for rec in caplog.records if "Ignoring --backend=uv" in rec.message]) == 1


@pytest.mark.parametrize(
    ("backend", "env_backend", "expected"),
    [
        pytest.param("uv", None, (UV, "cli"), id="cli"),
        pytest.param(None, "uv", (UV, "env"), id="env"),
    ],
)
def test_venv_without_record_resolves_like_a_fresh_one(
    tmp_path: Path, backend: str | None, env_backend: str | None, expected: tuple[str, str]
) -> None:
    (venv_dir := tmp_path / "demo").mkdir()
    (venv_dir / "pyvenv.cfg").touch()

    venv: Final[Venv] = Venv(venv_dir, backend=BackendOptions(cli=backend, env=env_backend))

    assert (venv.backend_name, venv.backend_source) == expected


def test_package_name_determination_preserves_install_error(mocker: MockerFixture, tmp_path: Path) -> None:
    (tmp_path / "pyvenv.cfg").touch()
    venv: Final[Venv] = Venv(tmp_path)
    backend: Final[MockType] = mocker.create_autospec(Backend, instance=True)
    # Python before 3.14 ignores a keyword argument naming a method of an autospec
    backend.cooldown_args.return_value = []
    backend.install.return_value = subprocess.CompletedProcess(
        ["pip", "install", "requires-newer-python"],
        1,
        stdout="",
        stderr="ERROR: Package 'requires-newer-python' requires a different Python\n",
    )
    mocker.patch("pipx.venv.get_backend", autospec=True, return_value=backend)
    mocker.patch.object(venv, "list_installed_packages", return_value=set(), autospec=True)
    mocker.patch("pipx.venv.get_site_packages", return_value=[], autospec=True)

    with pytest.raises(PipxError) as excinfo:
        venv.install_package_no_deps("requires-newer-python", [], None)

    error: Final[str] = str(excinfo.value)
    assert ("requires a different Python" in error, "Cannot determine package name from spec" in error) == (
        True,
        False,
    )


@pytest.mark.parametrize(
    "dist_info_dirs",
    [
        pytest.param(["blacken-1.0.dist-info"], id="wheel-filename"),
        pytest.param(["cooltool-1.0.dist-info"], id="rewritten-metadata"),
        pytest.param(["cooltool-1.0.dist-info", "blacken-9.0.dist-info"], id="added-distribution"),
    ],
)
def test_package_name_determination_rejects_name_not_matching_dist_info(
    mocker: MockerFixture, tmp_path: Path, dist_info_dirs: list[str]
) -> None:
    venv: Final[Venv] = _probe_venv(mocker, tmp_path, "blacken", dist_info_dirs)

    with pytest.raises(PipxError, match=r"declares\s+the\s+name\s+'blacken'"):
        venv.install_package_no_deps("https://example.com/cooltool-1.0-py3-none-any.whl", [], None)


def _probe_venv(mocker: MockerFixture, site_packages: Path, listed_name: str, dist_info_dirs: list[str]) -> Venv:
    def install(**_kwargs: object) -> subprocess.CompletedProcess[str]:
        for dist_info_dir in dist_info_dirs:
            (site_packages / dist_info_dir).mkdir()
        return subprocess.CompletedProcess(["pip", "install"], 0, stdout="", stderr="")

    (root := site_packages / "probe-venv").mkdir()
    (root / "pyvenv.cfg").touch()
    venv: Final[Venv] = Venv(root)
    backend: Final[MockType] = mocker.create_autospec(Backend, instance=True, **{"cooldown_args.return_value": []})
    # Python 3.11's create_autospec drops a side_effect passed as a keyword for a child method
    backend.install.side_effect = install
    mocker.patch("pipx.venv.get_backend", autospec=True, return_value=backend)
    mocker.patch.object(venv, "list_installed_packages", side_effect=[{"pip"}, {"pip", listed_name}], autospec=True)
    mocker.patch("pipx.venv.get_site_packages", return_value=[site_packages], autospec=True)
    return venv


@pytest.mark.parametrize(
    "spec",
    [
        pytest.param("https://example.com/cool_tool-1.0-py3-none-any.whl", id="wheel"),
        pytest.param("git+https://example.com/source.whl", id="repository"),
        pytest.param("Cool.Tool", id="distribution"),
    ],
)
def test_package_name_determination_accepts_normalized_dist_info_name(
    mocker: MockerFixture, tmp_path: Path, spec: str
) -> None:
    venv: Final[Venv] = _probe_venv(mocker, tmp_path, "Cool.Tool", ["cool_tool-1.0.dist-info"])

    assert venv.install_package_no_deps(spec, [], None) == "Cool.Tool"


@pytest.mark.parametrize(
    "symlinks",
    [
        pytest.param(
            True, id="symlinks", marks=pytest.mark.skipif(sys.platform == "win32", reason="venv copies on Windows")
        ),
        pytest.param(False, id="copies"),
    ],
)
@pytest.mark.usefixtures("pipx_temp_env")
def test_install_from_bootstrap_venv_records_interpreter_outside_it(tmp_path: Path, symlinks: bool) -> None:
    EnvBuilder(symlinks=symlinks).create(bootstrap := tmp_path / "bootstrap")
    _, bootstrap_python, _ = get_venv_paths(bootstrap)

    assert not run_pipx_cli(["install", "--python", str(bootstrap_python), PKG["pycowsay"]["spec"]])

    recorded: Final[Path | None] = PipxMetadata(CTX.venvs / "pycowsay").source_interpreter
    assert recorded is not None
    assert (recorded.is_file(), recorded.is_relative_to(bootstrap)) == (True, False)


def test_install_locked_package_drops_editable_with_value(mocker: MockerFixture, tmp_path: Path) -> None:
    (root := tmp_path / "venv").mkdir()
    (root / "pyvenv.cfg").touch()
    (project := tmp_path / "project").mkdir()
    (lock_file := tmp_path / "pylock.toml").write_text("", encoding="utf-8")
    venv: Final[Venv] = Venv(root)
    backend: Final[MockType] = mocker.create_autospec(Backend, instance=True)
    backend.cooldown_args.return_value = []
    backend.install_lock.return_value = subprocess.CompletedProcess(["pip", "install"], 1, stdout="", stderr="")
    mocker.patch("pipx.venv.get_backend", autospec=True, return_value=backend)

    with pytest.raises(PipxError, match="Error installing packages from"):
        venv.install_package(
            package_name="project",
            package_or_url=str(project),
            pip_args=["--editable", "--pre"],
            exposure=ExposureOptions(),
            is_main_package=True,
            lock_file=lock_file,
        )

    assert backend.install_lock.call_args.kwargs["pip_args"] == []


def test_installed_distribution_names_parses_shared_pth_entries(
    venv_with_site_packages: _SitePackagesVenv, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    venv, (purelib_demo, _), _ = venv_with_site_packages
    purelib: Final[Path] = purelib_demo.parent
    (cwd_dir := tmp_path / "cwd").mkdir()
    (cwd_dir / "stray-1.0.dist-info").mkdir()
    monkeypatch.chdir(cwd_dir)

    (relative_shared := venv.root / "shared-site").mkdir()
    (relative_shared / "shared_pkg-1.0.dist-info").mkdir()
    (purelib / PIPX_SHARED_PTH).write_text("\n   \n# comment\nimport os\n../shared-site   \n", encoding="utf-8")

    assert venv.installed_distribution_names(include_shared=True) == {"demo", "demo2", "shared-pkg"}


def test_install_package_detects_name_mismatch_with_localhost_file_uri(
    venv_with_site_packages: _SitePackagesVenv, mocker: MockerFixture, tmp_path: Path
) -> None:
    venv, (purelib_demo, _), _ = venv_with_site_packages
    purelib: Final[Path] = purelib_demo.parent
    (venv.root / "pyvenv.cfg").touch()
    (project := tmp_path / "local-project").mkdir()
    localhost_uri: Final[str] = project.resolve().as_uri().replace("file://", "file://LOCALHOST", 1)

    def install(**_kwargs: object) -> subprocess.CompletedProcess[str]:
        (dist_info := purelib / "real_name-1.0.dist-info").mkdir()
        (dist_info / "METADATA").write_text("Name: real-name\nVersion: 1.0\n", encoding="utf-8")
        (dist_info / "direct_url.json").write_text(json.dumps({"url": localhost_uri}), encoding="utf-8")
        return subprocess.CompletedProcess(["pip", "install"], 0, stdout="", stderr="")

    backend: Final[MockType] = mocker.create_autospec(Backend, instance=True, **{"cooldown_args.return_value": []})
    backend.install.side_effect = install
    mocker.patch("pipx.venv.get_backend", autospec=True, return_value=backend)

    with pytest.raises(InstalledNameMismatchError) as error:
        venv.install_package(
            package_name="declared-name",
            package_or_url=str(project),
            pip_args=[],
            exposure=ExposureOptions(),
            is_main_package=True,
        )

    assert error.value.installed_name == "real-name"
