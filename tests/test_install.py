from __future__ import annotations

import json
import os
import platform
import re
import shutil
import stat
import subprocess
import sys
import threading
from contextlib import contextmanager
from functools import partial
from http.server import SimpleHTTPRequestHandler
from pathlib import Path
from socketserver import ThreadingTCPServer
from typing import TYPE_CHECKING, Final

import pytest

from harness import (
    ONLY_LINUX,
    SKIP_IF_WINDOWS,
    MakePylock,
    app_name,
    current_log_file,
    drop_extra_app,
    local_git_spec,
    pipx_subprocess_env,
    run_pipx_cli,
    unwrap_log_text,
    write_wheel,
)
from package_info import PKG
from pipx import main, shared_libs
from pipx.constants import EXIT_CODE_OK, PIPX_SHARED_PTH
from pipx.paths import CTX
from pipx.pipx_metadata_file import PIPX_INFO_FILENAME, PackageInfo, PipxMetadata
from pipx.redact import redact_url_credentials
from pipx.shared_libs import SHARED_LIBS_MAX_AGE_SEC, shared_libs_auto_upgrade_disabled
from pipx.venv import Venv

if TYPE_CHECKING:
    from collections.abc import Callable, Generator, Sequence

    from pytest_mock import MockerFixture, MockType


@pytest.fixture
def pipx_with_umask(
    tmp_path: Path, pipx_local_pypiserver: str
) -> Callable[[int, list[str]], subprocess.CompletedProcess[str]]:
    use_nonlocal_nss: Final[str] = r"""
from pathlib import Path
from unittest.mock import patch

from pipx.main import cli

read_text = Path.read_text


def read_nsswitch(path, *args, **kwargs):
    if path == Path("/etc/nsswitch.conf"):
        return "passwd: files systemd sss\ngroup: files systemd sss\n"
    return read_text(path, *args, **kwargs)


with patch.object(Path, "read_text", read_nsswitch):
    raise SystemExit(cli())
"""

    def invoke(umask: int, args: list[str]) -> subprocess.CompletedProcess[str]:
        return subprocess.run(
            [sys.executable, "-c", use_nonlocal_nss, *args],
            env=os.environ
            | {
                "PIPX_HOME": str(tmp_path / "storage" / "home"),
                "PIPX_BIN_DIR": str(tmp_path / "bin"),
                "PIPX_MAN_DIR": str(tmp_path / "man"),
                "PIPX_SHARED_LIBS": str(tmp_path / "shared-parent" / "shared"),
                "PIPX_DEFAULT_PYTHON": sys.executable,
                "PIP_INDEX_URL": pipx_local_pypiserver,
                "UV_INDEX_URL": pipx_local_pypiserver,
                "UV_CACHE_DIR": str(tmp_path / "uv-cache"),
            },
            umask=umask,
            capture_output=True,
            encoding="utf-8",
            check=False,
        )

    return invoke


@ONLY_LINUX
@pytest.mark.parametrize(
    ("backend", "umask", "mode"),
    [
        pytest.param("pip", 0o002, 0o755, id="pip-group-write"),
        pytest.param("uv", 0o002, 0o755, id="uv-group-write"),
        pytest.param("pip", 0o077, 0o700, id="pip-owner-only"),
    ],
)
def test_install_creates_safe_directories(
    tmp_path: Path,
    pipx_with_umask: Callable[[int, list[str]], subprocess.CompletedProcess[str]],
    backend: str,
    umask: int,
    mode: int,
) -> None:
    (existing := tmp_path / "bin").mkdir()
    existing.chmod(0o750)
    result = pipx_with_umask(umask, ["install", "--backend", backend, "pycowsay"])

    assert result.returncode == 0, result.stderr
    home = tmp_path / "storage" / "home"
    venv = home / "venvs" / "pycowsay"
    site_packages = next(venv.glob("lib/python*/site-packages"))
    assert {path: stat.S_IMODE(path.stat().st_mode) for path in (home.parent, home, venv, site_packages, existing)} == {
        home.parent: mode,
        home: mode,
        venv: mode,
        site_packages: mode,
        existing: 0o750,
    }
    assert (venv / PIPX_INFO_FILENAME).is_file()


@ONLY_LINUX
def test_run_creates_safe_shared_libraries_and_cache(
    tmp_path: Path, pipx_with_umask: Callable[[int, list[str]], subprocess.CompletedProcess[str]]
) -> None:
    result = pipx_with_umask(0o002, ["run", "--backend", "pip", "pycowsay", "hello from pipx"])

    assert result.returncode == 0, result.stderr
    assert "hello from pipx" in result.stdout
    shared = tmp_path / "shared-parent" / "shared"
    shared_site_packages = next(shared.glob("lib/python*/site-packages"))
    shared_pth = next((tmp_path / "storage" / "home" / ".cache").glob(f"*/lib/python*/site-packages/{PIPX_SHARED_PTH}"))
    assert (
        stat.S_IMODE(shared.parent.stat().st_mode),
        stat.S_IMODE(shared_site_packages.stat().st_mode),
        stat.S_IMODE(shared_pth.parent.stat().st_mode),
        stat.S_IMODE((shared_site_packages / "pip" / "_internal").stat().st_mode),
        shared_pth.read_text(encoding="utf-8").splitlines()[0],
    ) == (0o755, 0o755, 0o755, 0o755, str(shared_site_packages))


@ONLY_LINUX
def test_reinstall_creates_safe_backup_parent(
    tmp_path: Path, pipx_with_umask: Callable[[int, list[str]], subprocess.CompletedProcess[str]]
) -> None:
    installed = pipx_with_umask(0o002, ["install", "--backend", "pip", "pycowsay"])
    assert installed.returncode == 0, installed.stderr

    rebuilt = pipx_with_umask(0o002, ["reinstall", "--backend", "pip", "pycowsay"])

    assert rebuilt.returncode == 0, rebuilt.stderr
    assert stat.S_IMODE((tmp_path / "storage" / "home" / ".trash").stat().st_mode) == 0o755


@ONLY_LINUX
def test_install_leaves_existing_group_write_permissions_untouched(
    tmp_path: Path, pipx_with_umask: Callable[[int, list[str]], subprocess.CompletedProcess[str]]
) -> None:
    (existing := tmp_path / "storage").mkdir()
    existing.chmod(0o775)

    result = pipx_with_umask(0o002, ["install", "--backend", "pip", "pycowsay"])

    assert (result.returncode, stat.S_IMODE(existing.stat().st_mode)) == (1, 0o775)
    assert "Cannot write the shared pip path" in " ".join(result.stderr.split())


def test_help_text(capsys: pytest.CaptureFixture[str], mocker: MockerFixture) -> None:
    mocker.patch.object(sys, "exit", side_effect=ValueError("raised in test to exit early"), autospec=True)
    with pytest.raises(ValueError, match="raised in test to exit early"):
        run_pipx_cli(["install", "--help"])
    assert "apps you can run from anywhere" in capsys.readouterr().out


@pytest.mark.parametrize("backend", ["pip", "uv"])
@pytest.mark.usefixtures("pipx_temp_env")
def test_install_wheel_from_file_url(dotted_app_wheel: Path, tmp_path: Path, backend: str) -> None:
    wheel_dir: Final[Path] = tmp_path / "wheels with spaces"
    wheel_dir.mkdir()
    package_spec: Final[str] = dotted_app_wheel.rename(wheel_dir / dotted_app_wheel.name).as_uri()

    assert not run_pipx_cli(["install", "--backend", backend, package_spec])

    assert (
        PipxMetadata(CTX.venvs / "foo-bar-x").main_package.package_or_url,
        (CTX.bin_dir / app_name("tool3.12")).is_file(),
    ) == (package_spec, True)


@pytest.mark.parametrize("backend", [pytest.param("pip", id="pip"), pytest.param("uv", id="uv")])
@pytest.mark.usefixtures("pipx_temp_env")
def test_install_named_wheel_from_relative_reference(
    dotted_app_wheel: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, backend: str
) -> None:
    (caller := tmp_path / "caller").mkdir()
    monkeypatch.chdir(caller)
    wheel: Final[Path] = dotted_app_wheel.rename(tmp_path / dotted_app_wheel.name)

    assert not run_pipx_cli(["install", "--backend", backend, f"foo-bar-x @ ../{wheel.name}"])
    assert PipxMetadata(CTX.venvs / "foo-bar-x").main_package.package_or_url == f"foo-bar-x @ {wheel.as_uri()}"


@pytest.mark.parametrize(
    ("package_name", "package_spec"),
    [
        pytest.param("pycowsay", "pycowsay", id="pycowsay"),
        pytest.param("black", PKG["black"]["spec"], id="black"),
    ],
)
@pytest.mark.usefixtures("pipx_temp_env")
def test_install_easy_packages(
    capsys: pytest.CaptureFixture[str],
    caplog: pytest.LogCaptureFixture,
    package_name: str,
    package_spec: str,
) -> None:
    install_packages(capsys, caplog, [package_spec], [package_name])


def install_packages(
    capsys: pytest.CaptureFixture[str],
    caplog: pytest.LogCaptureFixture,
    packages: list[str],
    package_names: Sequence[str],
) -> None:
    run_pipx_cli(["install", *packages, "--verbose"])
    out: Final[str] = capsys.readouterr().out
    assert (
        [f"installed package {package_name}" in out for package_name in package_names],
        # https://github.com/pypa/pipx/issues/217 tracks checking this warning on Windows too
        "symlink missing or pointing to unexpected location" in out and not sys.platform.startswith("win"),
        "not modifying" in out,
        "is not on your PATH environment variable" in out,
        "⚠️" in caplog.text,
        "WARNING" in caplog.text,
    ) == ([True] * len(package_names), False, False, False, False, False)


@pytest.mark.usefixtures("pipx_temp_env")
def test_install_easy_multiple_packages(
    capsys: pytest.CaptureFixture[str],
    caplog: pytest.LogCaptureFixture,
) -> None:
    install_packages(
        capsys,
        caplog,
        ["pycowsay", PKG["black"]["spec"]],
        ["pycowsay", "black"],
    )


@pytest.mark.usefixtures("pipx_temp_env")
def test_install_multiple_packages_reports_success_before_failure(capsys: pytest.CaptureFixture[str]) -> None:
    missing_package: Final[str] = "pipx-package-does-not-exist"

    return_code: Final[int] = run_pipx_cli(["install", "pycowsay", missing_package])

    captured = capsys.readouterr()
    assert (
        return_code,
        "installed package pycowsay" in captured.out,
        "Error installing pipx-package-does-not-exist" in captured.err,
        (CTX.venvs / "pycowsay").exists(),
        (CTX.venvs / missing_package).exists(),
    ) == (1, True, True, True, False)


@pytest.mark.usefixtures("pipx_temp_env")
def test_install_reports_its_completed_packages_when_a_saved_record_is_unreadable(
    capsys: pytest.CaptureFixture[str],
) -> None:
    (CTX.venvs / "broken").mkdir(parents=True)
    (CTX.venvs / ".broken.txn").mkdir()

    assert run_pipx_cli(["install", "pycowsay", "broken"]) == 1

    assert (
        "Expected a regular file." in " ".join(capsys.readouterr().err.split()),
        PipxMetadata(CTX.venvs / "pycowsay").main_package.package,
    ) == (True, "pycowsay")


@pytest.mark.parametrize(
    "suffix",
    [
        pytest.param("/../../owned", id="parent-escape"),
        pytest.param("nested/name", id="separator"),
        pytest.param("has space", id="whitespace"),
    ],
)
@pytest.mark.usefixtures("pipx_temp_env")
def test_install_rejects_unsafe_suffix(capsys: pytest.CaptureFixture[str], suffix: str) -> None:
    return_code: Final[int] = run_pipx_cli(["install", "--suffix", suffix, "pycowsay"])

    assert (return_code, "Invalid suffix" in capsys.readouterr().err, (CTX.venvs / "pycowsay").exists()) == (
        1,
        True,
        False,
    )


@pytest.mark.parametrize(
    ("package_name", "package_spec"),
    [
        pytest.param("pycowsay", "pycowsay", id="pycowsay"),
        pytest.param("black", PKG["black"]["spec"], id="black"),
    ],
)
@SKIP_IF_WINDOWS
@pytest.mark.usefixtures("pipx_temp_env")
def test_install_easy_packages_globally(
    capsys: pytest.CaptureFixture[str],
    caplog: pytest.LogCaptureFixture,
    package_name: str,
    package_spec: str,
) -> None:
    install_packages(capsys, caplog, [package_spec], [package_name])


@pytest.mark.skipif(bool(os.getenv("FAST")), reason="skipping slow tests")
@pytest.mark.usefixtures("pipx_temp_env")
def test_install_tricky_packages(capsys: pytest.CaptureFixture[str], caplog: pytest.LogCaptureFixture) -> None:
    install_packages(capsys, caplog, [PKG["shell-functools"]["spec"]], ["shell-functools"])


@pytest.mark.usefixtures("pipx_temp_env")
def test_install_multiple_packages_when_some_already_installed(capsys: pytest.CaptureFixture[str]) -> None:
    run_pipx_cli(["install", "black", "pycowsay"])
    first: Final[str] = capsys.readouterr().out
    assert ("installed package black" in first, "installed package pycowsay" in first) == (True, True)

    run_pipx_cli(["install", "black", "pycowsay", "isort"])

    second: Final[str] = capsys.readouterr().out
    assert (
        "black" in second,
        "pycowsay" in second,
        "is already installed" in second,
        "installed package isort" in second,
    ) == (True, True, True, True)


@pytest.mark.skipif(bool(os.getenv("FAST")), reason="skipping slow tests")
@pytest.mark.usefixtures("pipx_temp_env")
def test_install_tricky_multiple_packages(
    capsys: pytest.CaptureFixture[str],
    caplog: pytest.LogCaptureFixture,
) -> None:
    packages: Final[list[str]] = ["pycowsay", "shell-functools"]

    install_packages(capsys, caplog, [PKG[package]["spec"] for package in packages], packages)


@pytest.mark.usefixtures("pipx_temp_env")
def test_install_package_spec_pinned(
    capsys: pytest.CaptureFixture[str],
    caplog: pytest.LogCaptureFixture,
) -> None:
    install_packages(capsys, caplog, [PKG["isort"]["spec"]], ["isort"])


@pytest.mark.usefixtures("pipx_temp_env")
def test_install_package_spec_vcs_url(
    capsys: pytest.CaptureFixture[str],
    caplog: pytest.LogCaptureFixture,
    empty_project: Path,
) -> None:
    install_packages(capsys, caplog, [local_git_spec(empty_project)], ["empty-project"])


@pytest.mark.usefixtures("pipx_temp_env")
def test_install_package_spec_archive_url(
    capsys: pytest.CaptureFixture[str],
    caplog: pytest.LogCaptureFixture,
    empty_project: Path,
) -> None:
    with _served_archive_spec(empty_project) as package_spec:
        install_packages(capsys, caplog, [package_spec], ["empty-project"])


@contextmanager
def _served_archive_spec(project: Path) -> Generator[str, None, None]:
    archive: Final[Path] = Path(
        shutil.make_archive(str(project.parent / "empty-project-0.1.0"), "zip", project.parent, project.name)
    )
    handler: Final[partial[SimpleHTTPRequestHandler]] = partial(SimpleHTTPRequestHandler, directory=str(project.parent))
    # not http.server.HTTPServer: its bind resolves the host name, which stalls for 30 s on macOS CI runners
    with ThreadingTCPServer(("127.0.0.1", 0), handler) as server:
        threading.Thread(target=server.serve_forever, daemon=True).start()
        try:
            yield f"http://127.0.0.1:{server.server_address[1]}/{archive.name}"
        finally:
            server.shutdown()


@pytest.mark.parametrize(
    ("backend", "archive_name"),
    [pytest.param("pip", "empty-project", id="pip"), pytest.param("uv", "${PIPX_ARCHIVE_NAME}", id="uv")],
)
@pytest.mark.usefixtures("pipx_temp_env")
def test_reinstall_keeps_authenticated_archive_source(
    backend: str, archive_name: str, empty_project: Path, package_cache_dir: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("PIPX_ARCHIVE_NAME", "empty-project")
    with _served_archive_spec(empty_project) as archive:
        spec: Final[str] = f"empty-project @ {archive.replace('/empty-project-', f'/{archive_name}-')}?token=fixture"
        index: Final[str] = f"{archive.rpartition('/')[0]}/simple/?token=fixture"
        assert not run_pipx_cli([
            "install",
            "--backend",
            backend,
            "--index-url",
            index,
            f"--pip-args=--find-links={package_cache_dir}",
            spec,
        ])
        assert not run_pipx_cli(["reinstall", "empty-project"])

    record: Final[PackageInfo] = PipxMetadata(CTX.venvs / "empty-project").main_package
    assert (record.package_or_url, record.package_version) == (spec, "0.1.0")


@pytest.mark.usefixtures("pipx_temp_env")
def test_force_install(capsys: pytest.CaptureFixture[str]) -> None:
    run_pipx_cli(["install", "pycowsay"])
    assert "installed package" in capsys.readouterr().out
    run_pipx_cli(["install", "pycowsay"])
    skipped: Final[str] = capsys.readouterr().out
    assert (
        "installed package" in skipped,
        "pycowsay" in skipped,
        "is already installed" in skipped,
    ) == (False, True, True)

    run_pipx_cli(["install", "pycowsay", "--force"])

    assert "Installing to existing venv" in capsys.readouterr().out


@pytest.mark.usefixtures("pipx_temp_env")
def test_force_install_does_not_record_internal_pip_args() -> None:
    assert run_pipx_cli(["install", PKG["pycowsay"]["spec"]]) == 0
    assert (
        run_pipx_cli(["install", PKG["pycowsay"]["spec"], "--force"]),
        PipxMetadata(CTX.venvs / "pycowsay").main_package.pip_args,
    ) == (0, [])


@pytest.mark.parametrize(
    ("pip_args", "recorded"),
    [
        pytest.param("-r requirements.txt", [], id="requirement"),
        pytest.param("--requirement=requirements.txt", [], id="requirement-equals"),
        pytest.param("-rrequirements.txt", [], id="requirement-attached"),
        pytest.param("-qr requirements.txt", ["-q"], id="requirement-clustered"),
        pytest.param("--log pip.log", [], id="log"),
        pytest.param("--log-f pip.log", [], id="log-abbreviated"),
    ],
)
@pytest.mark.usefixtures("pipx_temp_env")
def test_install_does_not_record_one_shot_pip_args(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, pip_args: str, recorded: list[str]
) -> None:
    (tmp_path / "requirements.txt").write_text("", encoding="utf-8")
    monkeypatch.chdir(tmp_path)

    assert not run_pipx_cli(["install", "--backend", "pip", f"--pip-args=--no-cache-dir {pip_args}", "pycowsay"])

    assert PipxMetadata(CTX.venvs / "pycowsay").main_package.pip_args == ["--no-cache-dir", *recorded]


@pytest.mark.usefixtures("pipx_temp_env")
def test_install_applies_one_shot_pip_args_to_its_own_run(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.chdir(tmp_path)

    assert not run_pipx_cli(["install", "--backend", "pip", "--pip-args=--log pip.log", "pycowsay"])

    assert (tmp_path / "pip.log").stat().st_size


@pytest.mark.parametrize("backend", ["pip", "uv"])
@pytest.mark.usefixtures("pipx_temp_env")
def test_failed_force_install_keeps_recorded_metadata(
    dotted_app_wheel: Path, make_wheel: Callable[[dict[str, str]], Path], backend: str
) -> None:
    assert not run_pipx_cli(["install", "--backend", backend, str(dotted_app_wheel)])
    metadata_path: Final[Path] = CTX.venvs / "foo-bar-x" / PIPX_INFO_FILENAME
    recorded: Final[str] = metadata_path.read_text(encoding="utf-8")
    # data files unpack into the venv root before the installer writes INSTALLER, here a directory, and fails
    make_wheel({
        "foo_bar_x-1.data/data/pipx_metadata.json": "{}",
        "foo_bar_x-1.dist-info/INSTALLER/placeholder": "",
        "foo_bar_x-1.dist-info/METADATA": "Metadata-Version: 2.1\nName: foo-bar-x\nVersion: 1\n",
        "foo_bar_x-1.dist-info/WHEEL": "Wheel-Version: 1.0\nRoot-Is-Purelib: true\nTag: py3-none-any\n",
        "foo_bar_x-1.dist-info/RECORD": "",
    })

    assert (
        run_pipx_cli(["install", "--force", str(dotted_app_wheel)]),
        metadata_path.read_text(encoding="utf-8"),
    ) == (1, recorded)


@pytest.mark.parametrize(
    ("package_name", "display_name", "install_args", "has_dependency_apps"),
    [
        pytest.param(
            "pygdbmi",
            "pygdbmi_test",
            [PKG["pygdbmi"]["spec"], "--suffix=_test"],
            False,
            id="library-with-suffix",
        ),
        pytest.param("requests", "requests", ["requests==2.31.0"], True, id="dependency-apps"),
    ],
)
@pytest.mark.usefixtures("pipx_temp_env")
def test_install_no_apps_guidance(
    capsys: pytest.CaptureFixture[str],
    package_name: str,
    display_name: str,
    install_args: list[str],
    has_dependency_apps: bool,
) -> None:
    return_code: Final[int] = run_pipx_cli(["install", *install_args])

    # pipx wraps the message to the terminal width, which can split any of the phrases below across lines
    error: Final[str] = " ".join(capsys.readouterr().err.split())
    assert (
        return_code,
        f"No apps associated with package {display_name}" in error,
        f"pipx inject <environment> {package_name}" in error,
        f"--preinstall {package_name}" in error,
        "--include-resources-from PACKAGE" in error,
    ) == (1, True, True, True, has_dependency_apps)


@pytest.mark.usefixtures("pipx_temp_env")
def test_install_records_expected_app() -> None:
    assert not run_pipx_cli(["install", "--app", "pycowsay", PKG["pycowsay"]["spec"]])

    assert PipxMetadata(CTX.venvs / "pycowsay").main_package.expected_apps == ["pycowsay"]


# the grouped row mirrors a `pipx manifest lock` output: nab gates every package on the tool's group and the lock
# names that group as its default
@pytest.mark.parametrize("group", [pytest.param(None, id="flat"), pytest.param("pycowsay", id="grouped")])
@pytest.mark.parametrize(
    ("backend", "pip_args"),
    [
        pytest.param("pip", [], id="pip"),
        pytest.param(
            "uv",
            ["--pip-args=--no-deps"],
            id="uv",
            marks=pytest.mark.skipif(shutil.which("uv") is None, reason="uv is not installed"),
        ),
    ],
)
@pytest.mark.usefixtures("pipx_temp_env")
def test_install_from_pylock(make_pylock: MakePylock, backend: str, pip_args: list[str], group: str | None) -> None:
    lock_file: Final[Path] = make_pylock("pycowsay", "0.0.0.2", group)

    assert not run_pipx_cli(["install", "--backend", backend, *pip_args, "--lock", str(lock_file), "pycowsay>=0"])

    metadata: Final[PackageInfo] = PipxMetadata(CTX.venvs / "pycowsay").main_package
    assert (
        metadata.package_version,
        metadata.lock_file,
        (CTX.bin_dir / app_name("pycowsay")).exists(),
    ) == ("0.0.0.2", lock_file.resolve(), True)


@pytest.mark.skipif(shutil.which("uv") is None, reason="uv binary not on PATH")
@pytest.mark.parametrize(
    ("recorded", "other"), [pytest.param("pip", "uv", id="pip"), pytest.param("uv", "pip", id="uv")]
)
@pytest.mark.usefixtures("pipx_temp_env")
def test_install_force_pylock_keeps_the_recorded_backend(make_pylock: MakePylock, recorded: str, other: str) -> None:
    lock_file: Final[Path] = make_pylock("pycowsay", "0.0.0.2", None)
    assert not run_pipx_cli(["install", "--backend", recorded, PKG["pycowsay"]["spec"]])

    assert not run_pipx_cli(["install", "--force", "--backend", other, "--lock", str(lock_file), "pycowsay>=0"])

    metadata: Final[PipxMetadata] = PipxMetadata(CTX.venvs / "pycowsay")
    assert (metadata.backend, metadata.main_package.lock_file) == (recorded, lock_file.resolve())


@pytest.mark.parametrize(
    ("backend", "backend_option"),
    [
        pytest.param("pip", "--uploaded-prior-to P7D", id="pip"),
        pytest.param(
            "uv",
            "--exclude-newer P7D",
            id="uv",
            marks=pytest.mark.skipif(shutil.which("uv") is None, reason="uv is not installed"),
        ),
    ],
)
@pytest.mark.usefixtures("pipx_temp_env")
def test_install_cooldown(
    package_cache_dir: Path, caplog: pytest.LogCaptureFixture, backend: str, backend_option: str
) -> None:
    assert not run_pipx_cli([
        "install",
        "--backend",
        backend,
        "--cooldown",
        "7",
        f"--pip-args=--no-index --find-links={package_cache_dir}",
        PKG["pycowsay"]["spec"],
    ])

    metadata: Final[PackageInfo] = PipxMetadata(CTX.venvs / "pycowsay").main_package
    assert (backend_option in caplog.text, metadata.cooldown_days) == (True, 7)


@pytest.mark.parametrize(
    "backend",
    [
        pytest.param("pip", id="pip"),
        pytest.param("uv", id="uv", marks=pytest.mark.skipif(shutil.which("uv") is None, reason="uv is not installed")),
    ],
)
@pytest.mark.usefixtures("pipx_temp_env")
def test_editable_install_with_cooldown(empty_project: Path, package_cache_dir: Path, backend: str) -> None:
    assert not run_pipx_cli([
        "install",
        "--backend",
        backend,
        "--editable",
        "--cooldown",
        "7",
        f"--pip-args=--no-index --find-links={package_cache_dir}",
        str(empty_project),
    ])

    metadata: Final[PackageInfo] = PipxMetadata(CTX.venvs / "empty-project").main_package
    assert ("--editable" in metadata.pip_args, metadata.cooldown_days) == (True, 7)


@pytest.mark.parametrize(
    ("cli_args", "expected_days"),
    [
        pytest.param([], 7, id="env"),
        pytest.param(["--cooldown", "3"], 3, id="flag-wins"),
    ],
)
@pytest.mark.usefixtures("pipx_temp_env")
def test_install_env_cooldown(
    package_cache_dir: Path,
    caplog: pytest.LogCaptureFixture,
    monkeypatch: pytest.MonkeyPatch,
    cli_args: list[str],
    expected_days: int,
) -> None:
    monkeypatch.setattr(main, "_COOLDOWN", 7)

    assert not run_pipx_cli([
        "install",
        "--backend",
        "pip",
        *cli_args,
        f"--pip-args=--no-index --find-links={package_cache_dir}",
        PKG["pycowsay"]["spec"],
    ])

    metadata: Final[PackageInfo] = PipxMetadata(CTX.venvs / "pycowsay").main_package
    assert (f"--uploaded-prior-to P{expected_days}D" in caplog.text, metadata.cooldown_days) == (True, expected_days)


@pytest.mark.usefixtures("pipx_temp_env")
def test_install_env_cooldown_opted_out_by_flag(
    package_cache_dir: Path, caplog: pytest.LogCaptureFixture, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(main, "_COOLDOWN", 7)

    assert not run_pipx_cli([
        "install",
        "--backend",
        "pip",
        "--cooldown",
        "0",
        f"--pip-args=--no-index --find-links={package_cache_dir}",
        PKG["pycowsay"]["spec"],
    ])

    metadata: Final[PackageInfo] = PipxMetadata(CTX.venvs / "pycowsay").main_package
    assert ("--uploaded-prior-to" in caplog.text, metadata.cooldown_days) == (False, 0)


@pytest.mark.usefixtures("pipx_temp_env")
def test_install_env_cooldown_outranks_recorded(
    package_cache_dir: Path, caplog: pytest.LogCaptureFixture, monkeypatch: pytest.MonkeyPatch
) -> None:
    pip_args: Final[str] = f"--pip-args=--no-index --find-links={package_cache_dir}"
    assert not run_pipx_cli(["install", "--backend", "pip", "--cooldown", "7", pip_args, PKG["pycowsay"]["spec"]])
    caplog.clear()

    monkeypatch.setattr(main, "_COOLDOWN", 3)
    assert not run_pipx_cli(["install", "--backend", "pip", "--force", pip_args, PKG["pycowsay"]["spec"]])

    metadata: Final[PackageInfo] = PipxMetadata(CTX.venvs / "pycowsay").main_package
    assert ("--uploaded-prior-to P3D" in caplog.text, metadata.cooldown_days) == (True, 3)


@pytest.mark.parametrize("value", [pytest.param("-1", id="negative"), pytest.param("invalid", id="not-an-integer")])
def test_install_rejects_invalid_cooldown(value: str, capsys: pytest.CaptureFixture[str]) -> None:
    with pytest.raises(SystemExit, match="2"):
        run_pipx_cli(["install", "--cooldown", value, "pycowsay"])

    assert "--cooldown must be a non-negative integer" in capsys.readouterr().err


@pytest.mark.parametrize(
    "editable_args",
    [pytest.param([], id="wheel"), pytest.param(["--editable"], id="editable")],
)
@pytest.mark.usefixtures("pipx_temp_env")
def test_install_source_from_pylock(
    make_pylock: Callable[[str, str], Path],
    make_project_with_dependency: Callable[[str], Path],
    editable_args: list[str],
) -> None:
    project: Final[Path] = make_project_with_dependency("pycowsay==0.0.0.2")
    lock_file: Final[Path] = make_pylock("pycowsay", "0.0.0.2")

    assert not run_pipx_cli(["install", *editable_args, "--lock", str(lock_file), str(project)])

    metadata: Final[PackageInfo] = PipxMetadata(CTX.venvs / "empty-project").main_package
    assert (metadata.package_version, metadata.lock_file, metadata.resources.apps, metadata.pip_args) == (
        "0.1.0",
        lock_file.resolve(),
        [app_name("empty-project")],
        editable_args,
    )


@pytest.mark.usefixtures("pipx_temp_env")
def test_install_rejects_incomplete_pylock(
    make_pylock: Callable[[str, str], Path],
    make_project_with_dependency: Callable[[str], Path],
    capsys: pytest.CaptureFixture[str],
) -> None:
    project: Final[Path] = make_project_with_dependency("black==22.8.0")
    lock_file: Final[Path] = make_pylock("pycowsay", "0.0.0.2")

    assert run_pipx_cli(["install", "--lock", str(lock_file), str(project)])

    assert (
        "does not satisfy empty-project" in capsys.readouterr().err,
        (CTX.venvs / "empty-project").exists(),
    ) == (True, False)


@pytest.mark.parametrize(
    ("package_spec", "environment", "expected_error"),
    [
        pytest.param("pycowsay==999", "pycowsay", r"does\s+not\s+satisfy\s+pycowsay==999", id="version"),
        pytest.param("black", "black", r"does\s+not\s+contain\s+black", id="package"),
    ],
)
@pytest.mark.usefixtures("pipx_temp_env")
def test_install_rejects_target_outside_pylock(
    make_pylock: Callable[[str, str], Path],
    capsys: pytest.CaptureFixture[str],
    package_spec: str,
    environment: str,
    expected_error: str,
) -> None:
    lock_file: Final[Path] = make_pylock("pycowsay", "0.0.0.2")

    assert run_pipx_cli(["install", "--lock", str(lock_file), package_spec])

    error: Final[str] = unwrap_log_text(capsys.readouterr().err)
    assert (
        re.search(expected_error, error) is not None,
        (CTX.venvs / environment).exists(),
    ) == (True, False)


@pytest.mark.usefixtures("pipx_temp_env")
def test_install_rejects_invalid_pylock(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    (lock_file := tmp_path / "pylock.toml").write_text("invalid = true\n", encoding="utf-8")

    assert run_pipx_cli(["install", "--lock", str(lock_file), "pycowsay"])

    assert (
        "Error installing packages from" in unwrap_log_text(capsys.readouterr().err),
        (CTX.venvs / "pycowsay").exists(),
    ) == (True, False)


@pytest.mark.parametrize(
    "command",
    [
        pytest.param(["install", "--force", "pycowsay"], id="force"),
        pytest.param(["reinstall", "pycowsay"], id="reinstall"),
    ],
)
@pytest.mark.usefixtures("pipx_temp_env")
def test_install_reapplies_recorded_pylock(make_pylock: Callable[[str, str], Path], command: list[str]) -> None:
    lock_file: Final[Path] = make_pylock("pycowsay", "0.0.0.2")
    assert not run_pipx_cli(["install", "--lock", str(lock_file), "pycowsay"])
    (marker := CTX.venvs / "pycowsay" / "marker").touch()

    assert not run_pipx_cli(command)

    metadata: Final[PackageInfo] = PipxMetadata(CTX.venvs / "pycowsay").main_package
    assert (marker.exists(), metadata.package_version, metadata.lock_file) == (
        False,
        "0.0.0.2",
        lock_file.resolve(),
    )


@pytest.mark.usefixtures("pipx_temp_env")
def test_install_restores_environment_after_pylock_mismatch(make_pylock: Callable[[str, str], Path]) -> None:
    lock_file: Final[Path] = make_pylock("pycowsay", "0.0.0.2")
    assert not run_pipx_cli(["install", "--lock", str(lock_file), "pycowsay"])
    (marker := CTX.venvs / "pycowsay" / "marker").touch()

    assert run_pipx_cli(["install", "--force", "--lock", str(lock_file), "pycowsay==999"])

    metadata: Final[PackageInfo] = PipxMetadata(CTX.venvs / "pycowsay").main_package
    assert (marker.exists(), metadata.package_version, metadata.lock_file) == (
        True,
        "0.0.0.2",
        lock_file.resolve(),
    )


@pytest.mark.usefixtures("pipx_temp_env")
def test_install_upgrade_skips_pylock(
    make_pylock: Callable[[str, str], Path], capsys: pytest.CaptureFixture[str]
) -> None:
    lock_file: Final[Path] = make_pylock("pycowsay", "0.0.0.2")
    assert not run_pipx_cli(["install", "--lock", str(lock_file), "pycowsay"])
    capsys.readouterr()

    assert not run_pipx_cli(["install", "--upgrade", "pycowsay==999"])

    metadata: Final[PackageInfo] = PipxMetadata(CTX.venvs / "pycowsay").main_package
    assert (
        "Not upgrading locked package pycowsay. Update its lock file and run `pipx reinstall pycowsay`."
        in unwrap_log_text(capsys.readouterr().out),
        metadata.package_version,
        metadata.lock_file,
    ) == (True, "0.0.0.2", lock_file.resolve())


@pytest.mark.usefixtures("pipx_temp_env")
def test_install_rejects_cooldown_for_recorded_pylock(
    make_pylock: Callable[[str, str], Path], capsys: pytest.CaptureFixture[str]
) -> None:
    lock_file: Final[Path] = make_pylock("pycowsay", "0.0.0.2")
    assert not run_pipx_cli(["install", "--lock", str(lock_file), "pycowsay"])
    capsys.readouterr()

    assert run_pipx_cli(["install", "--force", "--cooldown", "7", "pycowsay"])

    metadata: Final[PackageInfo] = PipxMetadata(CTX.venvs / "pycowsay").main_package
    assert (
        "--cooldown cannot modify a locked environment" in unwrap_log_text(capsys.readouterr().err),
        metadata.package_version,
        metadata.lock_file,
    ) == (True, "0.0.0.2", lock_file.resolve())


@pytest.mark.usefixtures("pipx_temp_env")
def test_install_env_cooldown_ignored_for_pylock(
    make_pylock: Callable[[str, str], Path], monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(main, "_COOLDOWN", 7)
    lock_file: Final[Path] = make_pylock("pycowsay", "0.0.0.2")

    assert not run_pipx_cli(["install", "--lock", str(lock_file), "pycowsay"])

    metadata: Final[PackageInfo] = PipxMetadata(CTX.venvs / "pycowsay").main_package
    assert (metadata.cooldown_days, metadata.lock_file) == (None, lock_file.resolve())


@pytest.mark.parametrize(
    "cutoff",
    [
        pytest.param("--uploaded-prior-to P30D", id="separate-value"),
        pytest.param("--uploaded-prior-to=P30D", id="attached-value"),
        pytest.param("--uploaded-prior=P30D", id="abbreviated-option"),
    ],
)
@pytest.mark.usefixtures("pipx_temp_env")
def test_pip_install_refuses_two_upload_cutoffs(
    cutoff: str, empty_project_wheel: Path, capsys: pytest.CaptureFixture[str], mocker: MockerFixture
) -> None:
    create: Final[MockType] = mocker.patch.object(Venv, "create_venv", autospec=True)

    assert run_pipx_cli([
        "install",
        "--backend",
        "pip",
        "--cooldown",
        "7",
        f"--pip-args={cutoff}",
        str(empty_project_wheel),
    ])

    assert (
        "cannot use --uploaded-prior-to together with a pipx cooldown" in unwrap_log_text(capsys.readouterr().err),
        (CTX.venvs / "empty-project").exists(),
    ) == (True, False)
    create.assert_not_called()


@pytest.mark.parametrize(
    ("package_args", "created_name", "lock_name", "expected_error"),
    [
        pytest.param(
            ["pycowsay", "black"],
            "pylock.test.toml",
            "pylock.test.toml",
            "--lock accepts one package spec",
            id="packages",
        ),
        pytest.param(
            ["--preinstall", "black", "pycowsay"],
            "pylock.test.toml",
            "pylock.test.toml",
            "--lock cannot be combined with --preinstall",
            id="preinstall",
        ),
        pytest.param(
            ["--upgrade", "pycowsay"],
            "pylock.test.toml",
            "pylock.test.toml",
            "--lock cannot be combined with --upgrade",
            id="upgrade",
        ),
        pytest.param(
            ["--cooldown", "7", "pycowsay"],
            "pylock.test.toml",
            "pylock.test.toml",
            "--lock cannot be combined with --cooldown",
            id="cooldown",
        ),
        pytest.param(["pycowsay"], "lock.toml", "lock.toml", "Rename the lock file 'lock.toml'", id="name"),
        pytest.param(["pycowsay"], "pylock.test.toml", "pylock.missing.toml", "Lock file does not exist", id="missing"),
    ],
)
@pytest.mark.usefixtures("pipx_temp_env")
def test_install_rejects_invalid_pylock_options(
    make_pylock: Callable[[str, str], Path],
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
    *,
    package_args: list[str],
    created_name: str,
    lock_name: str,
    expected_error: str,
) -> None:
    make_pylock("pycowsay", "0.0.0.2").rename(tmp_path / created_name)

    assert run_pipx_cli(["install", "--lock", str(tmp_path / lock_name), *package_args])

    assert expected_error in unwrap_log_text(capsys.readouterr().err)


@pytest.mark.parametrize(
    ("app_args", "expected_error"),
    [
        pytest.param(["--app", "missing"], "expected app missing", id="one"),
        pytest.param(
            ["--app", "missing", "--app", "absent"],
            "expected apps absent, missing",
            id="multiple",
        ),
    ],
)
@pytest.mark.usefixtures("pipx_temp_env")
def test_install_missing_expected_app_rolls_back(
    capsys: pytest.CaptureFixture[str], app_args: list[str], expected_error: str
) -> None:
    return_code: Final[int] = run_pipx_cli(["install", *app_args, PKG["pycowsay"]["spec"]])

    error: Final[str] = " ".join(capsys.readouterr().err.split())
    assert (
        return_code,
        f"Package pycowsay does not provide {expected_error}. Available apps: pycowsay." in error,
        (CTX.venvs / "pycowsay").exists(),
        (CTX.bin_dir / app_name("pycowsay")).exists(),
    ) == (1, True, False, False)


@pytest.mark.parametrize(
    ("package_spec", "setup_commands"),
    [
        pytest.param("pycowsay>=0", [], id="satisfied"),
        pytest.param("pycowsay==999", [["pin", "pycowsay"]], id="pinned"),
    ],
)
@pytest.mark.usefixtures("pipx_temp_env")
def test_install_upgrade_records_expected_app_without_package_change(
    package_spec: str, setup_commands: list[list[str]]
) -> None:
    for command in [["install", PKG["pycowsay"]["spec"]], *setup_commands]:
        assert not run_pipx_cli(command)

    assert not run_pipx_cli(["install", "--upgrade", "--app", "pycowsay", package_spec])

    assert PipxMetadata(CTX.venvs / "pycowsay").main_package.expected_apps == ["pycowsay"]


@pytest.mark.usefixtures("pipx_temp_env")
def test_install_accepts_expected_dependency_app(local_extras_wheel: Path) -> None:
    assert not run_pipx_cli(["install", "--include-deps", "--app", "pycowsay", f"{local_extras_wheel}[cow]"])

    assert PipxMetadata(CTX.venvs / "repeatme").main_package.expected_apps == ["pycowsay"]


@pytest.mark.usefixtures("pipx_temp_env")
def test_install_upgrade_reexposes_expected_dependency_resources(
    root: Path, tmp_path: Path, local_manpage_wheel: Path
) -> None:
    project: Final[Path] = tmp_path / "expected-dependency-app"
    shutil.copytree(root / "testdata/empty_project", project)
    pyproject: Final[Path] = project / "pyproject.toml"
    pyproject.write_text(
        pyproject.read_text(encoding="utf-8").replace(
            'requires-python = ">=3.10"\n',
            f'dependencies = [\n  "local-manpage @ {local_manpage_wheel.as_uri()}",\n]\nrequires-python = ">=3.10"\n',
        ),
        encoding="utf-8",
    )
    assert not run_pipx_cli(["install", "--include-deps", "--app", "local-manpage", str(project)])
    app_path: Final[Path] = CTX.bin_dir / app_name("local-manpage")
    man_path: Final[Path] = CTX.man_dir / "man1/local-manpage.1"
    app_path.unlink()
    man_path.unlink()
    pyproject.write_text(
        pyproject.read_text(encoding="utf-8").replace('version = "0.1.0"', 'version = "0.2.0"'),
        encoding="utf-8",
    )

    assert not run_pipx_cli(["install", "--upgrade", str(project)])

    assert (app_path.exists(), man_path.exists()) == (True, True)


@pytest.mark.usefixtures("pipx_temp_env")
def test_install_upgrade_removes_dropped_app(two_app_project: Path, capsys: pytest.CaptureFixture[str]) -> None:
    assert not run_pipx_cli(["install", str(two_app_project)])
    drop_extra_app(two_app_project)
    assert not run_pipx_cli(["install", "--upgrade", str(two_app_project)])
    capsys.readouterr()

    assert not run_pipx_cli(["list"])

    assert (
        sorted(path.name for path in CTX.bin_dir.iterdir()),
        "empty-project-extra" in capsys.readouterr().out,
    ) == ([app_name("empty-project")], False)


@pytest.mark.usefixtures("pipx_temp_env")
def test_install_expected_app_rejects_multiple_specs(capsys: pytest.CaptureFixture[str]) -> None:
    assert run_pipx_cli(["install", "--app", "pycowsay", "pycowsay", PKG["black"]["spec"]])

    assert (
        "--app accepts one package spec" in capsys.readouterr().err,
        (CTX.venvs / "pycowsay").exists(),
        (CTX.venvs / "black").exists(),
    ) == (True, False, False)


@pytest.mark.usefixtures("pipx_temp_env")
def test_install_force_preserves_expected_app() -> None:
    assert not run_pipx_cli(["install", "--app", "pycowsay", PKG["pycowsay"]["spec"]])

    assert not run_pipx_cli(["install", "--force", PKG["pycowsay"]["spec"]])

    assert (
        PipxMetadata(CTX.venvs / "pycowsay").main_package.expected_apps,
        tuple(CTX.venvs.glob(".pycowsay-*-pipx-backup")),
    ) == (["pycowsay"], ())


@pytest.mark.parametrize("locked", [pytest.param(False, id="plain"), pytest.param(True, id="lock")])
@pytest.mark.usefixtures("pipx_temp_env")
def test_install_force_keeps_pin(make_pylock: MakePylock, locked: bool) -> None:
    assert not run_pipx_cli(["install", PKG["pycowsay"]["spec"]])
    assert not run_pipx_cli(["pin", "pycowsay"])
    lock_args: Final[dict[bool, list[str]]] = {False: [], True: ["--lock", str(make_pylock("pycowsay", "0.0.0.2"))]}

    assert not run_pipx_cli(["install", "--force", *lock_args[locked], PKG["pycowsay"]["spec"]])

    assert PipxMetadata(CTX.venvs / "pycowsay").main_package.pinned


@pytest.mark.usefixtures("pipx_temp_env")
def test_install_force_pylock_keeps_injected_packages(
    make_pylock: MakePylock, capsys: pytest.CaptureFixture[str]
) -> None:
    assert not run_pipx_cli(["install", PKG["pycowsay"]["spec"]])
    assert not run_pipx_cli(["inject", "pycowsay", PKG["black"]["spec"]])
    lock_file: Final[Path] = make_pylock("pycowsay", "0.0.0.2")
    venv_dir: Final[Path] = CTX.venvs / "pycowsay"
    # a rollback publishes a copy in place of the environment, so an untouched environment keeps its directory
    inode: Final[int] = venv_dir.stat().st_ino

    assert run_pipx_cli(["install", "--force", "--lock", str(lock_file), "pycowsay>=0"])

    metadata: Final[PipxMetadata] = PipxMetadata(venv_dir)
    assert (
        "pipx uninject pycowsay black" in capsys.readouterr().err,
        list(metadata.injected_packages),
        metadata.main_package.lock_file,
        venv_dir.stat().st_ino,
    ) == (True, ["black"], None, inode)


@pytest.mark.usefixtures("pipx_temp_env")
def test_install_backup_failure_preserves_existing_environment(
    capsys: pytest.CaptureFixture[str], mocker: MockerFixture
) -> None:
    assert not run_pipx_cli(["install", "--app", "pycowsay", PKG["pycowsay"]["spec"]])
    mocker.patch("pipx.commands.transaction.copytree", autospec=True, side_effect=OSError("disk full"))

    assert run_pipx_cli(["install", "--force", PKG["pycowsay"]["spec"]])

    assert (
        "pipx could not back up environment pycowsay: disk full" in capsys.readouterr().err,
        PipxMetadata(CTX.venvs / "pycowsay").main_package.expected_apps,
        (CTX.bin_dir / app_name("pycowsay")).exists(),
    ) == (True, ["pycowsay"], True)


@pytest.mark.parametrize(
    "command",
    [
        pytest.param(["install", "--force", "{project}"], id="install-force"),
        pytest.param(["install", "--upgrade", "{project}"], id="install-upgrade"),
        pytest.param(["upgrade", "empty-project"], id="upgrade"),
        pytest.param(["reinstall", "empty-project"], id="reinstall"),
    ],
)
def test_install_missing_recorded_app_restores_existing_environment(
    missing_expected_app_project: Path,
    capsys: pytest.CaptureFixture[str],
    command: list[str],
) -> None:
    assert run_pipx_cli([part.format(project=missing_expected_app_project) for part in command])

    metadata: Final[PackageInfo] = PipxMetadata(CTX.venvs / "empty-project").main_package
    error: Final[str] = " ".join(capsys.readouterr().err.split())
    assert (
        "Package empty-project does not provide expected app empty-project. Available apps: none." in error,
        metadata.package_version,
        metadata.expected_apps,
        metadata.resources.apps,
        (CTX.bin_dir / app_name("empty-project")).exists(),
    ) == (True, "0.1.0", ["empty-project"], [app_name("empty-project")], True)


@pytest.fixture
def missing_expected_app_project(
    pipx_temp_env: None,  # ruff:ignore[unused-function-parameter]  # required so the temp env is active while the project is built
    capsys: pytest.CaptureFixture[str],
    root: Path,
    tmp_path: Path,
) -> Path:
    project: Final[Path] = tmp_path / "expected-app-project"
    shutil.copytree(root / "testdata/empty_project", project)
    assert not run_pipx_cli(["install", "--app", "empty-project", str(project)])
    capsys.readouterr()

    pyproject: Final[Path] = project / "pyproject.toml"
    pyproject.write_text(
        pyproject
        .read_text(encoding="utf-8")
        .replace('version = "0.1.0"', 'version = "0.2.0"')
        .replace('scripts.empty-project = "empty_project.main:cli"\n', "")
        .replace('entry-points."pipx.run".empty-project = "empty_project.main:cli"\n', ""),
        encoding="utf-8",
    )
    return project


@pytest.mark.usefixtures("pipx_temp_env")
def test_install_same_package_twice_no_force(capsys: pytest.CaptureFixture[str]) -> None:
    assert not run_pipx_cli(["install", "pycowsay"])
    assert not run_pipx_cli(["install", "pycowsay"])
    out: Final[str] = capsys.readouterr().out
    assert ("is already installed" in out, "pipx upgrade" in out, "0.0.0.2" in out) == (True, True, True)


@pytest.mark.usefixtures("pipx_temp_env")
def test_install_upgrade_installs_missing_package(capsys: pytest.CaptureFixture[str]) -> None:
    assert not run_pipx_cli(["install", "--upgrade", PKG["black"]["spec"]])
    assert "installed package black 22.8.0" in capsys.readouterr().out


@pytest.mark.usefixtures("pipx_temp_env")
def test_install_upgrade_reconciles_package_spec(capsys: pytest.CaptureFixture[str]) -> None:
    assert not run_pipx_cli(["install", PKG["black"]["spec"]])

    assert not run_pipx_cli(["install", "--upgrade", "--upgrade-strategy=eager", "black==22.10.0"])
    metadata: Final[PackageInfo] = PipxMetadata(CTX.venvs / "black").main_package
    assert (
        "upgraded package black from 22.8.0 to 22.10.0" in capsys.readouterr().out,
        metadata.package_version,
        metadata.pip_args,
    ) == (True, "22.10.0", [])

    assert not run_pipx_cli(["install", "--upgrade", "black<22.9"])
    assert (
        "upgraded package black from 22.10.0 to 22.8.0" in capsys.readouterr().out,
        PipxMetadata(CTX.venvs / "black").main_package.package_version,
    ) == (True, "22.8.0")


@pytest.mark.parametrize(
    ("arguments", "expected"),
    [
        pytest.param(["black==22.8.0"], r"'black' (22.8.0\t) is already installed", id="repeat"),
        pytest.param(["--upgrade", "black==22.8.0"], r"black 22.8.0\t already satisfies black==22.8.0", id="satisfied"),
        pytest.param(["--upgrade", "black==22.10.0"], r"upgraded package black from 22.8.0\t to 22.10.0", id="upgrade"),
    ],
)
@pytest.mark.usefixtures("pipx_temp_env")
def test_install_escapes_recorded_version(
    capsys: pytest.CaptureFixture[str], arguments: list[str], expected: str
) -> None:
    assert not run_pipx_cli(["install", PKG["black"]["spec"]])
    metadata_path: Final[Path] = CTX.venvs / "black" / PIPX_INFO_FILENAME
    metadata = json.loads(metadata_path.read_text(encoding="utf-8"))
    metadata["main_package"]["package_version"] = "22.8.0\t"
    metadata_path.write_text(json.dumps(metadata), encoding="utf-8")
    capsys.readouterr()

    assert not run_pipx_cli(["install", *arguments])

    output: Final[str] = capsys.readouterr().out
    assert ("\t" in output, expected in " ".join(output.split())) == (False, True)


@pytest.mark.usefixtures("pipx_temp_env")
def test_install_upgrade_pip_args_keep_recorded_index(package_cache_dir: Path) -> None:
    index_args: Final[list[str]] = ["--no-index", f"--find-links={package_cache_dir}"]
    assert not run_pipx_cli(["install", f"--pip-args={' '.join(index_args)}", PKG["black"]["spec"]])

    assert not run_pipx_cli(["install", "--upgrade", "--pip-args=--no-cache-dir", "black==22.10.0"])

    metadata: Final[PackageInfo] = PipxMetadata(CTX.venvs / "black").main_package
    assert (metadata.package_version, metadata.pip_args) == ("22.10.0", [*index_args, "--no-cache-dir"])


@pytest.mark.usefixtures("pipx_temp_env")
def test_install_upgrade_multiple_existing(capsys: pytest.CaptureFixture[str]) -> None:
    package_specs: Final[list[str]] = [PKG["black"]["spec"], PKG["pycowsay"]["spec"]]
    assert run_pipx_cli(["install", *package_specs]) == EXIT_CODE_OK
    capsys.readouterr()

    assert run_pipx_cli(["install", "--upgrade", *package_specs]) == EXIT_CODE_OK
    output: Final[str] = capsys.readouterr().out
    assert ("black 22.8.0 already satisfies" in output, "pycowsay 0.0.0.2 already satisfies" in output) == (
        True,
        True,
    )


@pytest.mark.usefixtures("pipx_temp_env")
def test_install_reuses_empty_environment_dir() -> None:
    (CTX.venvs / "pycowsay").mkdir(parents=True)
    assert (
        run_pipx_cli(["install", PKG["pycowsay"]["spec"]]),
        PipxMetadata(CTX.venvs / "pycowsay").main_package.package,
    ) == (EXIT_CODE_OK, "pycowsay")


@pytest.mark.usefixtures("pipx_temp_env")
def test_install_upgrade_satisfied_spec_is_offline(capsys: pytest.CaptureFixture[str], mocker: MockerFixture) -> None:
    assert not run_pipx_cli(["install", PKG["black"]["spec"]])
    check_shared: Final[MockType] = mocker.patch.object(Venv, "check_upgrade_shared_libs", autospec=True)
    upgrade_package: Final[MockType] = mocker.patch.object(Venv, "upgrade_package", autospec=True)

    assert not run_pipx_cli(["install", "--upgrade", "black>=22,<23"])

    assert (
        "black 22.8.0 already satisfies black>=22,<23" in capsys.readouterr().out,
        check_shared.call_count,
        upgrade_package.call_count,
    ) == (True, 0, 0)


@pytest.mark.parametrize(
    ("requirement", "exit_code", "message"),
    [
        pytest.param("mytool", EXIT_CODE_OK, "mytool 1.0 already satisfies mytool", id="already-satisfied"),
        pytest.param("mytool==2.0", 1, "Use `pipx upgrade mytool` to keep its recorded source", id="source-change"),
    ],
)
@pytest.mark.usefixtures("pipx_temp_env")
def test_install_upgrade_keeps_direct_source(
    capsys: pytest.CaptureFixture[str], tmp_path: Path, requirement: str, exit_code: int, message: str
) -> None:
    wheel: Final[Path] = write_wheel(tmp_path / "original", "mytool", "1.0")
    write_wheel(tmp_path / "index", "mytool", "2.0")
    assert not run_pipx_cli(["install", str(wheel)])
    original: Final[str | None] = PipxMetadata(CTX.venvs / "mytool").main_package.package_or_url
    capsys.readouterr()

    assert (
        run_pipx_cli([
            "install",
            "--upgrade",
            f'--pip-args=--no-index --find-links="{tmp_path / "index"}"',
            requirement,
        ])
        == exit_code
    )

    stdout, stderr = capsys.readouterr()
    metadata: Final[PackageInfo] = PipxMetadata(CTX.venvs / "mytool").main_package
    assert (message in stdout + stderr, metadata.package_version, metadata.package_or_url) == (
        True,
        "1.0",
        original,
    )


@pytest.mark.usefixtures("pipx_temp_env")
def test_install_upgrade_satisfied_by_recorded_local_extra(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    wheel: Final[Path] = write_wheel(tmp_path, "mytool", "1.0", provides_extra=("tools",))
    assert not run_pipx_cli(["install", f"{wheel}[tools]"])
    capsys.readouterr()

    assert not run_pipx_cli(["install", "--upgrade", "mytool[tools]"])

    assert "mytool 1.0 already satisfies mytool[tools]" in capsys.readouterr().out


@pytest.mark.usefixtures("pipx_temp_env")
def test_install_upgrade_strategy_requires_upgrade(capsys: pytest.CaptureFixture[str]) -> None:
    assert (
        run_pipx_cli(["install", "--upgrade-strategy=eager", PKG["black"]["spec"]]),
        "--upgrade-strategy requires --upgrade" in capsys.readouterr().err,
    ) == (1, True)


@pytest.mark.parametrize(
    "index_args",
    [
        pytest.param(["--index-url", ""], id="index-url"),
        pytest.param(["--pip-args=--index-url="], id="index-in-pip-args"),
    ],
)
@pytest.mark.usefixtures("pipx_temp_env")
def test_install_rejects_empty_index(capsys: pytest.CaptureFixture[str], index_args: list[str]) -> None:
    assert run_pipx_cli(["install", *index_args, "pycowsay"])

    assert ("--index-url is empty" in capsys.readouterr().err, (CTX.venvs / "pycowsay").exists()) == (
        True,
        False,
    )


@pytest.mark.usefixtures("pipx_temp_env")
def test_install_existing_package_skips_shared_lib_maintenance(mocker: MockerFixture) -> None:
    assert run_pipx_cli(["install", PKG["pycowsay"]["spec"]]) == 0
    mocker.patch.object(shared_libs.SHARED_LIBS, "has_been_updated_this_run", False)
    mocker.patch(
        "pipx.shared_libs.time",
        return_value=shared_libs.SHARED_LIBS.pip_path.stat().st_mtime + SHARED_LIBS_MAX_AGE_SEC + 1,
        autospec=True,
    )
    run_subprocess: Final[MockType] = mocker.patch(
        "pipx.shared_libs.run_subprocess",
        autospec=True,
        return_value=subprocess.CompletedProcess(args=[], returncode=0, stdout="ModuleSpec", stderr=""),
    )

    run_pipx_cli(["install", PKG["pycowsay"]["spec"]])

    run_subprocess.assert_not_called()


@pytest.mark.usefixtures("pipx_temp_env")
def test_include_deps() -> None:
    assert not run_pipx_cli(["install", "requests==2.31.0", "--include-deps"])


@pytest.mark.usefixtures("pipx_temp_env")
def test_install_include_resources_from_dependency(
    local_extras_wheel: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    package: Final[str] = f"{local_extras_wheel}[tools]"

    assert not run_pipx_cli(["install", package, "--include-resources-from", "PyCowsay"])

    metadata: Final[PackageInfo] = PipxMetadata(CTX.venvs / "repeatme").main_package
    assert (
        metadata.exposure.include_resources_from,
        (CTX.bin_dir / app_name("pycowsay")).exists(),
        (CTX.bin_dir / app_name("black")).exists(),
        (CTX.man_dir / "man6" / "pycowsay.6").exists(),
    ) == (["pycowsay"], True, False, True)
    capsys.readouterr()
    assert not run_pipx_cli(["list"])
    output: Final[str] = capsys.readouterr().out
    assert (f"    - {app_name('pycowsay')}" in output, f"    - {app_name('black')}" in output) == (True, False)


@pytest.mark.usefixtures("pipx_temp_env")
def test_install_force_replaces_included_dependency_resources(local_extras_wheel: Path) -> None:
    package: Final[str] = f"{local_extras_wheel}[tools]"
    assert not run_pipx_cli(["install", package, "--include-resources-from", "pycowsay"])

    assert not run_pipx_cli(["install", "--force", package, "--include-resources-from", "black"])

    metadata: Final[PackageInfo] = PipxMetadata(CTX.venvs / "repeatme").main_package
    assert (
        metadata.exposure.include_resources_from,
        (CTX.bin_dir / app_name("pycowsay")).exists(),
        (CTX.man_dir / "man6" / "pycowsay.6").exists(),
        (CTX.bin_dir / app_name("black")).exists(),
    ) == (["black"], False, False, True)


def test_install_preserves_colliding_dependency_resource(
    copied_dependency_resource: tuple[Path, bytes],
    local_extras_wheel: Path,
) -> None:
    exposed_app, first_contents = copied_dependency_resource
    assert not run_pipx_cli(["install", f"{local_extras_wheel}[cow]", "--include-deps"])

    assert exposed_app.read_bytes() == first_contents


@pytest.mark.usefixtures("pipx_temp_env")
def test_install_include_resources_from_missing_dependency_rolls_back(
    local_extras_wheel: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    package: Final[str] = f"{local_extras_wheel}[cow]"

    assert run_pipx_cli(["install", package, "--include-resources-from", "black"])

    error: Final[str] = " ".join(capsys.readouterr().err.split())
    assert (
        "Cannot expose resources from black for package repeatme. "
        "Dependencies with apps, manual pages, or shell completions: pycowsay." in error,
        (CTX.venvs / "repeatme").exists(),
    ) == (True, False)


@pytest.mark.parametrize(
    ("package_name", "package_spec"),
    [
        pytest.param(
            "zest-releaser",
            PKG["zest-releaser"]["spec"],
            id="zest-releaser",
            marks=[
                pytest.mark.skipif(
                    sys.platform == "darwin",
                    reason="Skipping zest-releaser due to missing Python 3.13 wheel for cmarkgfm on macOS",
                ),
                pytest.mark.skipif(
                    sys.version_info >= (3, 15),
                    reason="Skipping zest-releaser due to missing Python 3.15 wheel for comrak",
                ),
            ],
        ),
        pytest.param("tox-ini-fmt", PKG["tox-ini-fmt"]["spec"], id="tox-ini-fmt"),
    ],
)
@pytest.mark.usefixtures("pipx_temp_env")
def test_name_tricky_characters(
    caplog: pytest.LogCaptureFixture,
    capsys: pytest.CaptureFixture[str],
    package_name: str,
    package_spec: str,
) -> None:
    install_packages(capsys, caplog, [package_spec], [package_name])


@pytest.mark.usefixtures("pipx_temp_env")
def test_extra(capsys: pytest.CaptureFixture[str]) -> None:
    assert not run_pipx_cli(["install", "nox[tox_to_nox]==2023.4.22", "--include-deps"])
    assert f"- {app_name('tox')}\n" in capsys.readouterr().out


@pytest.mark.usefixtures("pipx_temp_env")
def test_install_local_extra(capsys: pytest.CaptureFixture[str], local_extras_project: Path) -> None:
    assert not run_pipx_cli(["install", f"{local_extras_project}[cow]", "--include-deps"])
    out: Final[str] = capsys.readouterr().out
    assert (f"- {app_name('pycowsay')}\n" in out, f"- {Path('man6/pycowsay.6')}\n" in out) == (True, True)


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
def test_install_bare_local_wheel_extra(
    local_extras_wheel: Path, monkeypatch: pytest.MonkeyPatch, backend: str
) -> None:
    monkeypatch.chdir(local_extras_wheel.parent)

    assert not run_pipx_cli(["install", "--backend", backend, f"{local_extras_wheel.name}[cow]", "--include-deps"])

    assert Venv(CTX.venvs / "repeatme").has_package("pycowsay")


@pytest.mark.usefixtures("pipx_temp_env")
def test_path_warning(monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture) -> None:
    assert not run_pipx_cli(["install", "pycowsay"])
    assert "is not on your PATH environment variable" not in unwrap_log_text(caplog.text)

    monkeypatch.setenv("PATH", "")
    assert not run_pipx_cli(["install", "pycowsay", "--force"])
    assert "is not on your PATH environment variable" in unwrap_log_text(caplog.text)


@SKIP_IF_WINDOWS
@pytest.mark.usefixtures("pipx_temp_env")
def test_existing_symlink_points_to_existing_wrong_location_warning(
    caplog: pytest.LogCaptureFixture, capsys: pytest.CaptureFixture[str]
) -> None:
    CTX.bin_dir.mkdir(exist_ok=True, parents=True)
    (CTX.bin_dir / "pycowsay").symlink_to(os.devnull)
    assert not run_pipx_cli(["install", "pycowsay"])
    captured = capsys.readouterr()
    assert (
        "File exists at" in unwrap_log_text(caplog.text),
        "symlink missing or pointing to unexpected location" in captured.out,
        # the bin dir is on PATH, so a symlink to the wrong location must not trigger the PATH warning
        "is not on your PATH environment variable" in captured.err,
    ) == (True, True, False)


@SKIP_IF_WINDOWS
@pytest.mark.usefixtures("pipx_temp_env")
def test_symlink_created_elsewhere_after_check_warning(
    mocker: MockerFixture, caplog: pytest.LogCaptureFixture, capsys: pytest.CaptureFixture[str]
) -> None:
    from pipx.commands import common  # ruff:ignore[import-outside-top-level]  # patch only the PATH lookup between check and link

    app: Final[Path] = CTX.bin_dir / "pycowsay"

    def link_elsewhere_meanwhile(name: str) -> None:
        if name == app.name and not app.is_symlink():
            app.symlink_to(os.devnull)

    mocker.patch.object(common, "which", autospec=True, side_effect=link_elsewhere_meanwhile)

    assert not run_pipx_cli(["install", "pycowsay"])

    assert (
        "File exists at" in unwrap_log_text(caplog.text),
        "symlink missing or pointing to unexpected location" in capsys.readouterr().out,
        app.readlink(),
    ) == (True, True, Path(os.devnull))


@SKIP_IF_WINDOWS
@pytest.mark.usefixtures("pipx_temp_env")
def test_symlink_that_keeps_failing_as_taken_raises(mocker: MockerFixture) -> None:
    app: Final[Path] = CTX.bin_dir / "pycowsay"
    symlink_to = Path.symlink_to

    def name_never_free(link: Path, target: Path) -> None:
        if link == app:
            raise FileExistsError(link)
        symlink_to(link, target)

    mocker.patch.object(Path, "symlink_to", autospec=True, side_effect=name_never_free)

    with pytest.raises(FileExistsError):
        run_pipx_cli(["install", "pycowsay"])


@SKIP_IF_WINDOWS
@pytest.mark.usefixtures("pipx_temp_env")
def test_existing_man_page_symlink_points_to_existing_wrong_location_warning(
    caplog: pytest.LogCaptureFixture, capsys: pytest.CaptureFixture[str]
) -> None:
    (CTX.man_dir / "man6").mkdir(exist_ok=True, parents=True)
    (CTX.man_dir / "man6" / "pycowsay.6").symlink_to(os.devnull)
    assert not run_pipx_cli(["install", "pycowsay"])
    assert (
        "File exists at" in unwrap_log_text(caplog.text),
        "symlink missing or pointing to unexpected location" in capsys.readouterr().out,
    ) == (True, True)


@SKIP_IF_WINDOWS
@pytest.mark.usefixtures("pipx_temp_env")
def test_existing_symlink_points_to_nothing(capsys: pytest.CaptureFixture[str]) -> None:
    CTX.bin_dir.mkdir(exist_ok=True, parents=True)
    (CTX.bin_dir / "pycowsay").symlink_to("/asdf/jkl")
    assert not run_pipx_cli(["install", "pycowsay"])
    # pipx replaces a dangling symlink without a warning
    assert "symlink missing or pointing to unexpected location" not in capsys.readouterr().out


@SKIP_IF_WINDOWS
@pytest.mark.usefixtures("pipx_temp_env")
def test_existing_man_page_symlink_points_to_nothing(capsys: pytest.CaptureFixture[str]) -> None:
    (CTX.man_dir / "man6").mkdir(exist_ok=True, parents=True)
    (CTX.man_dir / "man6" / "pycowsay.6").symlink_to("/asdf/jkl")
    assert not run_pipx_cli(["install", "pycowsay"])
    # pipx replaces a dangling symlink without a warning
    assert "symlink missing or pointing to unexpected location" not in capsys.readouterr().out


@pytest.mark.usefixtures("pipx_ultra_temp_env")
def test_pip_args_forwarded_to_shared_libs(
    capsys: pytest.CaptureFixture[str], caplog: pytest.LogCaptureFixture
) -> None:
    # an empty pipx home makes the next command upgrade the shared libraries
    assert shared_libs.SHARED_LIBS.needs_upgrade

    return_code: Final[int] = run_pipx_cli(["install", "--verbose", "--pip-args=--no-index", "pycowsay"])

    assert (
        return_code != 0,
        "Upgrading shared libraries in" in caplog.text,
        "ERROR: Could not find a version that satisfies the requirement pip" in capsys.readouterr().err,
        "Failed to upgrade shared libraries" in caplog.text,
    ) == (True, True, True, True)


@pytest.mark.usefixtures("pipx_temp_env")
def test_pip_args_forwarded_to_package_name_determination(capsys: pytest.CaptureFixture[str]) -> None:
    assert run_pipx_cli([
        "install",
        "https://github.com/psf/black/archive/22.8.0.zip",
        "--verbose",
        "--pip-args='--asdf'",
    ])
    err: Final[str] = capsys.readouterr().err
    assert ("--asdf" in err, "Cannot determine package name from spec" in err) == (True, False)


@pytest.mark.usefixtures("pipx_temp_env")
def test_install_url_refuses_wheel_whose_data_files_rename_it(
    make_wheel: Callable[[dict[str, str]], Path], capsys: pytest.CaptureFixture[str]
) -> None:
    metadata: Final[str] = "Metadata-Version: 2.1\nName: {}\nVersion: 1\n"
    wheel: Final[Path] = make_wheel({
        "foo_bar_x.py": "",
        "foo_bar_x-1.dist-info/METADATA": metadata.format("foo-bar-x"),
        "foo_bar_x-1.dist-info/WHEEL": "Wheel-Version: 1.0\nRoot-Is-Purelib: true\nTag: py3-none-any\n",
        "foo_bar_x-1.dist-info/RECORD": "",
        "foo_bar_x-1.data/purelib/foo_bar_x-1.dist-info/METADATA": metadata.format("pycowsay"),
    })

    assert run_pipx_cli(["install", "--backend", "pip", wheel.as_uri()])

    error: Final[str] = " ".join(capsys.readouterr().err.split())
    assert ("declares the name 'pycowsay'" in error, list(CTX.venvs.glob("*"))) == (True, [])


@pytest.mark.skipif(not sys.platform.startswith("win"), reason="Windows only")
@pytest.mark.usefixtures("pipx_temp_env")
def test_pip_args_with_windows_path(capsys: pytest.CaptureFixture[str]) -> None:
    assert run_pipx_cli([
        "install",
        "pycowsay",
        "--verbose",
        "--pip-args='--no-index --find-links=D:\\TEST\\DIR'",
    ])
    assert r"D:\\TEST\\DIR" in capsys.readouterr().err


@pytest.mark.parametrize("constraint_flag", ["-c ", "--constraint ", "--constraint="])
@pytest.mark.usefixtures("pipx_temp_env")
def test_pip_args_with_constraint_relative_path(
    constraint_flag: str, tmp_path: Path, caplog: pytest.LogCaptureFixture, monkeypatch: pytest.MonkeyPatch
) -> None:
    (constraints_file := tmp_path / "constraints.txt").write_text("black!=22.10.0", encoding="utf-8")
    monkeypatch.chdir(tmp_path)

    assert not run_pipx_cli(["install", f"--pip-args='{constraint_flag}constraints.txt'", "black"])

    assert (
        f"{constraint_flag}{constraints_file}" in caplog.text,
        PipxMetadata(CTX.venvs / "black").main_package.package_version,
    ) == (True, "22.8.0")


@pytest.mark.usefixtures("pipx_temp_env")
def test_pip_args_with_attached_constraint_records_absolute_path(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    (constraint_file := tmp_path / "constraints.txt").write_text("pycowsay==0.0.0.2", encoding="utf-8")
    monkeypatch.chdir(tmp_path)

    assert (
        run_pipx_cli(["install", "--pip-args=-cconstraints.txt", PKG["pycowsay"]["spec"]]),
        PipxMetadata(CTX.venvs / "pycowsay").main_package.pip_args[:1],
    ) == (0, [f"-c{constraint_file}"])


@pytest.mark.parametrize("constraint_flag", ["-c ", "--constraint ", "--constraint="])
@pytest.mark.usefixtures("pipx_ultra_temp_env")
def test_pip_args_with_wrong_constraint_fail(
    constraint_flag: str, tmp_path: Path, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    constraint_file_name: Final[str] = "constraints.txt"
    monkeypatch.chdir(tmp_path)

    assert run_pipx_cli(["install", f"--pip-args='{constraint_flag}{constraint_file_name}'", "pycowsay"])

    # pip phrases this as "requirements file" (<26) or "constraint file" (>=26), so match the common part
    assert f"[Errno 2] No such file or directory: {str(tmp_path / constraint_file_name)!r}" in capsys.readouterr().err


@pytest.mark.usefixtures("pipx_temp_env")
def test_install_suffix(capsys: pytest.CaptureFixture[str]) -> None:
    assert not run_pipx_cli(["install", PKG["pbr"]["spec"], "--suffix=_a"])
    output_a: Final[str] = capsys.readouterr().out
    assert not run_pipx_cli(["install", PKG["pbr"]["spec"], "--suffix=_b"])
    output_b: Final[str] = capsys.readouterr().out

    name_a, name_b = app_name("pbr_a"), app_name("pbr_b")
    assert (
        f"- {name_a}" in output_a,
        f"- {name_b}" in output_b,
        (CTX.bin_dir / name_a).exists(),
        (CTX.bin_dir / name_b).exists(),
    ) == (True, True, True, True)


@pytest.mark.usefixtures("pipx_temp_env")
def test_man_page_install(capsys: pytest.CaptureFixture[str]) -> None:
    assert not run_pipx_cli(["install", "pycowsay"])
    assert (
        f"- {Path('man6/pycowsay.6')}" in capsys.readouterr().out,
        (CTX.man_dir / "man6" / "pycowsay.6").exists(),
    ) == (True, True)


@pytest.mark.usefixtures("pipx_temp_env")
def test_editable_install_links_man_pages(capsys: pytest.CaptureFixture[str], local_manpage_project: Path) -> None:
    assert not run_pipx_cli(["install", "--editable", local_manpage_project.as_posix()])
    out: Final[str] = capsys.readouterr().out
    exposed_man_page: Final[Path] = CTX.man_dir / "man1" / "local-manpage.1"
    assert (
        f"- {app_name('local-manpage')}\n" in out,
        f"- {Path('man1/local-manpage.1')}" in out,
        (CTX.venvs / "local-manpage" / "share" / "man" / "man1" / "local-manpage.1").exists(),
        exposed_man_page.exists(),
    ) == (True, True, True, True)

    assert not run_pipx_cli(["uninstall", "local-manpage"])
    assert not exposed_man_page.exists()


_TEST_INSTALL_UV_FAILURE_SHOWS_UV_ERROR_PATTERN: Final[re.Pattern[str]] = re.compile(
    r"Errors from uv install:\n\s+error: .*\n.*no-such-dependency-for-pipx"
)


@pytest.mark.skipif(shutil.which("uv") is None, reason="uv binary not on PATH")
@pytest.mark.usefixtures("pipx_temp_env")
def test_install_uv_failure_shows_uv_error(
    make_project_with_dependency: Callable[[str], Path], capsys: pytest.CaptureFixture[str]
) -> None:
    project: Final[Path] = make_project_with_dependency("no-such-dependency-for-pipx")

    assert run_pipx_cli(["install", "--backend", "uv", str(project)])

    assert _TEST_INSTALL_UV_FAILURE_SHOWS_UV_ERROR_PATTERN.search(capsys.readouterr().err)


@pytest.mark.usefixtures("pipx_temp_env")
def test_install_in_terminal_keeps_installer_output_off_screen(
    capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    # patch each module's copy of the flag so the test holds wherever the terminal check is read
    for module in [
        module for name, module in sys.modules.items() if name.startswith("pipx") and hasattr(module, "STDERR_IS_TTY")
    ]:
        monkeypatch.setattr(module, "STDERR_IS_TTY", True)

    assert not run_pipx_cli(["install", "--backend", "pip", PKG["pycowsay"]["spec"]])

    captured = capsys.readouterr()
    assert ("installing pycowsay" in captured.err, "Collecting pycowsay" in captured.out + captured.err) == (
        True,
        False,
    )


@pytest.mark.usefixtures("pipx_temp_env")
@pytest.mark.parametrize("flags", [pytest.param([], id="plain"), pytest.param(["--verbose"], id="verbose")])
def test_install_pip_failure_prints_pip_error_once(
    make_project_with_dependency: Callable[[str], Path], capsys: pytest.CaptureFixture[str], flags: list[str]
) -> None:
    project: Final[Path] = make_project_with_dependency("no-such-dependency-for-pipx")

    assert run_pipx_cli(["install", "--backend", "pip", *flags, str(project)])

    captured = capsys.readouterr()
    assert (captured.out + captured.err).count("No matching distribution found for no-such-dependency-for-pipx") == 1


@pytest.mark.skipif(shutil.which("uv") is None, reason="uv binary not on PATH")
@pytest.mark.usefixtures("pipx_temp_env")
@pytest.mark.parametrize("flags", [pytest.param([], id="plain"), pytest.param(["--verbose"], id="verbose")])
def test_install_uv_failure_prints_uv_error_once(
    make_project_with_dependency: Callable[[str], Path], capsys: pytest.CaptureFixture[str], flags: list[str]
) -> None:
    project: Final[Path] = make_project_with_dependency("no-such-dependency-for-pipx")

    assert run_pipx_cli(["install", "--backend", "uv", *flags, str(project)])

    assert capsys.readouterr().err.count("No solution found when resolving dependencies") == 1


@pytest.mark.skipif(shutil.which("uv") is None, reason="uv binary not on PATH")
@pytest.mark.usefixtures("pipx_temp_env")
def test_install_verbose_masks_index_credentials(
    make_project_with_dependency: Callable[[str], Path], capsys: pytest.CaptureFixture[str]
) -> None:
    project: Final[Path] = make_project_with_dependency("no-such-dependency-for-pipx")
    index_args: Final[str] = "--no-index --index-url=https://alice:s3cr3t@127.0.0.1:9/simple/"

    assert run_pipx_cli(["install", "--verbose", "--backend", "uv", f"--pip-args={index_args}", str(project)])

    output: Final[str] = capsys.readouterr().err + current_log_file().read_text(encoding="utf-8")
    assert ("****:****@127.0.0.1" in output, "s3cr3t" in output) == (True, False)


@pytest.mark.skipif(shutil.which("uv") is None, reason="uv binary not on PATH")
@pytest.mark.usefixtures("pipx_temp_env")
@pytest.mark.parametrize(
    "spec",
    [
        pytest.param("https://alice:s3cr3t@127.0.0.1:9/pkg-1.0-py3-none-any.whl", id="url"),
        pytest.param("pkg @ https://alice:s3cr3t@127.0.0.1:9/pkg-1.0-py3-none-any.whl", id="named-url"),
    ],
)
@pytest.mark.parametrize("flags", [pytest.param([], id="quiet"), pytest.param(["--verbose"], id="verbose")])
def test_install_masks_spec_credentials(
    capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch, spec: str, flags: list[str]
) -> None:
    monkeypatch.setenv("UV_HTTP_RETRIES", "0")

    assert run_pipx_cli(["install", "--backend", "uv", *flags, spec])

    captured = capsys.readouterr()
    log: Final[str] = current_log_file().read_text(encoding="utf-8")
    assert "s3cr3t" not in captured.out + captured.err + log


@pytest.mark.usefixtures("pipx_temp_env")
@pytest.mark.parametrize(
    ("backend", "flags"),
    [
        pytest.param("pip", [], id="pip"),
        pytest.param("pip", ["--verbose"], id="pip-verbose"),
        # uv --verbose repeats the build error in its own debug log, so only its plain run isolates pipx's reporting
        pytest.param(
            "uv", [], id="uv", marks=pytest.mark.skipif(shutil.which("uv") is None, reason="uv binary not on PATH")
        ),
    ],
)
def test_install_name_probe_failure_prints_the_error_once(
    project_failing_to_build: Path, capsys: pytest.CaptureFixture[str], backend: str, flags: list[str]
) -> None:
    assert run_pipx_cli(["install", *flags, "--backend", backend, str(project_failing_to_build)])

    assert capsys.readouterr().err.count("pipx-test-build-failure") == 1


@pytest.fixture
def project_failing_to_build(tmp_path: Path) -> Path:
    # setup.py only, so pipx learns the name by installing it, and the build fails before anything installs
    (project := tmp_path / "fails-to-build").mkdir()
    (project / "setup.py").write_text("raise SystemExit('pipx-test-build-failure')\n", encoding="utf-8")
    return project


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
@pytest.mark.parametrize("flags", [pytest.param([], id="plain"), pytest.param(["--verbose"], id="verbose")])
def test_install_json_failure_carries_the_installer_error(
    make_project_with_dependency: Callable[[str], Path],
    capsys: pytest.CaptureFixture[str],
    backend: str,
    flags: list[str],
) -> None:
    project: Final[Path] = make_project_with_dependency("no-such-dependency-for-pipx")

    assert run_pipx_cli(["install", "--output", "json", *flags, "--backend", backend, str(project)])

    assert "no-such-dependency-for-pipx" in json.loads(capsys.readouterr().out)["errors"][0]["message"]


@pytest.mark.usefixtures("pipx_temp_env")
def test_install_json_rejected_suffix_message_is_not_wrapped(
    capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("COLUMNS", "40")

    assert run_pipx_cli(["install", "--output", "json", "--suffix", "nested/name", "pycowsay"])

    assert json.loads(capsys.readouterr().out)["errors"][0]["message"] == (
        "Invalid suffix 'nested/name'. Use only letters, digits, and the characters . _ - + @ so exposed file names "
        "stay inside pipx's directories."
    )


@pytest.mark.usefixtures("pipx_temp_env")
def test_install_json_failure_message_is_not_wrapped(
    make_project_with_dependency: Callable[[str], Path],
    capsys: pytest.CaptureFixture[str],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("COLUMNS", "40")
    project: Final[Path] = make_project_with_dependency("no-such-dependency-for-pipx")

    assert run_pipx_cli(["install", "--output", "json", "--backend", "pip", str(project)])

    message: Final[str] = json.loads(capsys.readouterr().out)["errors"][0]["message"]
    assert message.partition("\n")[0] == f"Error installing empty-project from spec {str(project)!r}."


@pytest.mark.skipif(shutil.which("uv") is None, reason="uv binary not on PATH")
@pytest.mark.usefixtures("pipx_temp_env")
def test_install_json_failure_keeps_what_the_terminal_showed(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    (project := tmp_path / "redraws").mkdir()
    (project / "setup.py").write_text(
        "import sys\nsys.stderr.write('pipx-redrawn-frame\\rpipx-final-frame\\n')\nraise SystemExit(1)\n",
        encoding="utf-8",
    )

    assert run_pipx_cli(["install", "--output", "json", "--verbose", "--backend", "uv", str(project)])

    message: Final[str] = json.loads(capsys.readouterr().out)["errors"][0]["message"]
    assert ("pipx-final-frame" in message, "pipx-redrawn-frame" in message) == (True, False)


_PIP_LOG_FILE_MATCH_PATTERN: Final[re.Pattern[str]] = re.compile(
    r"Full pip output in file:\s+(?P<log>\S.+)$", re.MULTILINE
)

_TEST_INSTALL_PIP_FAILURE_PATTERN: Final[re.Pattern[str]] = re.compile(
    r"pip failed (to build|while processing) package"
)


@pytest.mark.usefixtures("pipx_temp_env")
def test_install_pip_failure(capsys: pytest.CaptureFixture[str]) -> None:
    assert run_pipx_cli(["install", "weblate==4.3.1", "--verbose"])

    err: Final[str] = capsys.readouterr().err
    pip_log_file_match: Final[re.Match[str] | None] = _PIP_LOG_FILE_MATCH_PATTERN.search(err)
    assert pip_log_file_match
    assert (
        "Fatal error from pip" in err,
        Path(pip_log_file_match["log"]).exists(),
        _TEST_INSTALL_PIP_FAILURE_PATTERN.search(err) is not None,
    ) == (True, True, True)


@pytest.mark.usefixtures("pipx_temp_env")
def test_install_local_archive(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str], local_extras_wheel: Path
) -> None:
    monkeypatch.chdir(local_extras_wheel.parent)

    assert not run_pipx_cli(["install", "repeatme-0.1-py3-none-any.whl"])
    assert f"- {app_name('repeatme')}\n" in capsys.readouterr().out


@pytest.mark.parametrize(
    ("backend", "directory", "spec"),
    [
        pytest.param("pip", "source", str, id="path"),
        pytest.param(
            "uv",
            "source.whl",
            lambda project: f"real-pkg @ {project.as_uri()}",
            id="named-file-url",
            marks=pytest.mark.skipif(shutil.which("uv") is None, reason="uv binary not on PATH"),
        ),
    ],
)
@pytest.mark.usefixtures("pipx_temp_env")
def test_install_local_project_uses_built_name_when_backend_ignores_project_table(
    project_ignoring_project_table: Path, backend: str, directory: str, spec: Callable[[Path], str]
) -> None:
    project: Final[Path] = project_ignoring_project_table.rename(project_ignoring_project_table.with_name(directory))
    assert not run_pipx_cli(["install", "--backend", backend, spec(project)])

    assert (
        PipxMetadata(CTX.venvs / "real-pkg").main_package.package,
        (CTX.bin_dir / app_name("realapp")).exists(),
    ) == ("real-pkg", True)


@pytest.mark.parametrize(
    ("backend", "package"),
    [
        pytest.param("pip", "Foo_Bar.X", id="pip"),
        pytest.param(
            "uv",
            "foo-bar-x",
            id="uv",
            marks=pytest.mark.skipif(shutil.which("uv") is None, reason="uv binary not on PATH"),
        ),
    ],
)
@pytest.mark.parametrize("spec", [pytest.param(str, id="path"), pytest.param(Path.as_uri, id="file-url")])
@pytest.mark.usefixtures("pipx_temp_env")
def test_install_local_wheel_records_installer_name(
    make_wheel: Callable[[dict[str, str]], Path], backend: str, package: str, spec: Callable[[Path], str]
) -> None:
    wheel: Final[Path] = make_wheel({
        "foo_bar_x/__init__.py": "def main() -> None:\n    pass\n",
        "foo_bar_x-1.dist-info/METADATA": "Metadata-Version: 2.1\nName: Foo_Bar.X\nVersion: 1\n",
        "foo_bar_x-1.dist-info/WHEEL": "Wheel-Version: 1.0\nRoot-Is-Purelib: true\nTag: py3-none-any\n",
        "foo_bar_x-1.dist-info/entry_points.txt": "[console_scripts]\nfoo-bar-x = foo_bar_x:main\n",
        "foo_bar_x-1.dist-info/RECORD": "",
    })

    assert not run_pipx_cli(["install", "--backend", backend, spec(wheel)])

    assert (
        PipxMetadata(CTX.venvs / "foo-bar-x").main_package.package,
        (CTX.bin_dir / app_name("foo-bar-x")).exists(),
    ) == (package, True)


@pytest.mark.parametrize(
    "backend",
    [
        pytest.param("pip", id="pip"),
        pytest.param("uv", id="uv", marks=pytest.mark.skipif(shutil.which("uv") is None, reason="uv is not installed")),
    ],
)
@pytest.mark.parametrize(
    "directory",
    [
        pytest.param("scripts", id="plain"),
        pytest.param("scripts#123", id="hash"),
        pytest.param("Project #123", id="space-and-hash"),
    ],
)
@pytest.mark.usefixtures("pipx_temp_env")
def test_install_inline_script(inline_script: Path, backend: str, directory: str) -> None:
    (script_dir := inline_script.parent / directory).mkdir()
    script: Final[Path] = inline_script.rename(script_dir / inline_script.name)
    assert not run_pipx_cli(["install", "--backend", backend, str(script)])

    app: Final[Path] = CTX.bin_dir / app_name("hello")
    process: Final[subprocess.CompletedProcess[str]] = subprocess.run(
        [app],
        check=True,
        capture_output=True,
        text=True,
    )
    assert (process.stdout, run_pipx_cli(["uninstall", "hello"]), app.exists()) == ("installed\n", 0, False)


@SKIP_IF_WINDOWS
@pytest.mark.parametrize(
    ("backend", "options"),
    [
        pytest.param("pip", "", id="pip"),
        pytest.param(
            "uv",
            "--no-cache-dir --link-mode=symlink",
            id="uv",
            marks=pytest.mark.skipif(shutil.which("uv") is None, reason="uv is not installed"),
        ),
    ],
)
@pytest.mark.usefixtures("pipx_temp_env")
def test_private_inline_script_install_and_upgrade(inline_script: Path, backend: str, options: str) -> None:
    inline_script.chmod(0o600)
    cache: Final[Path] = inline_script.parent / "cache"
    assert not run_pipx_cli([
        "install",
        "--backend",
        backend,
        f'--pip-args=--cache-dir="{cache}" {options}',
        str(inline_script),
    ])
    environment: Final[Path] = CTX.venvs / "hello"
    [installed_source] = environment.glob("**/_pipx_script_hello/_script.py")
    [installed_metadata] = environment.glob("**/hello-*.dist-info/METADATA")
    assert (
        stat.S_IMODE(environment.stat().st_mode),
        installed_source.stat().st_mode & 0o077,
        installed_metadata.stat().st_mode & 0o077,
    ) == (0o700, 0, 0)
    first_version: Final[str | None] = PipxMetadata(environment).main_package.package_version
    inline_script.write_text(
        inline_script.read_text(encoding="utf-8").replace("installed", "updated"), encoding="utf-8"
    )
    assert not run_pipx_cli(["upgrade", "hello"])
    assert PipxMetadata(environment).main_package.package_version != first_version
    assert subprocess.check_output([CTX.bin_dir / app_name("hello")], text=True) == "updated\n"
    assert not run_pipx_cli(["reinstall", "hello"])
    assert (stat.S_IMODE(environment.stat().st_mode), cache.exists()) == (0o700, False)


@SKIP_IF_WINDOWS
@pytest.mark.parametrize(
    ("options", "message"),
    [
        pytest.param(["--global"], "globally", id="global"),
        pytest.param(["--pip-args=--user"], "--user", id="user-base"),
        pytest.param(["--pip-args=-t elsewhere"], "-t", id="target"),
        pytest.param(["--pip-args=--prefix=elsewhere"], "--prefix", id="prefix"),
    ],
)
@pytest.mark.usefixtures("pipx_temp_env")
def test_private_inline_script_requires_private_destination(
    inline_script: Path, options: list[str], message: str, capsys: pytest.CaptureFixture[str]
) -> None:
    inline_script.chmod(0o600)
    assert (
        run_pipx_cli([
            "install",
            *(option.replace("elsewhere", str(inline_script.parent / "elsewhere")) for option in options),
            str(inline_script),
        ])
        == 1
    )
    assert (
        message in capsys.readouterr().err,
        (inline_script.parent / "elsewhere").exists(),
        (CTX.bin_dir / app_name("hello")).exists(),
    ) == (True, False, False)


@pytest.mark.usefixtures("pipx_temp_env")
def test_install_inline_script_by_bare_relative_name(inline_script: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.chdir(inline_script.parent)

    assert (
        run_pipx_cli(["install", inline_script.name]),
        PipxMetadata(CTX.venvs / "hello").main_package.package_or_url,
    ) == (0, str(inline_script.resolve()))


@pytest.mark.usefixtures("pipx_temp_env")
@pytest.mark.parametrize(
    "app_options", [pytest.param([], id="inferred"), pytest.param(["--app", "hello-py"], id="matching-package-name")]
)
def test_install_upgrade_accepts_an_explicit_relative_script(
    inline_script: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str], app_options: list[str]
) -> None:
    monkeypatch.chdir(inline_script.parent)
    assert not run_pipx_cli(["install", *app_options, inline_script.name])
    capsys.readouterr()

    assert not run_pipx_cli(["install", "--upgrade", *app_options, inline_script.name])

    assert "upgraded package hello" in capsys.readouterr().out


@pytest.mark.parametrize(
    "directory",
    [pytest.param("[1]", id="whole-name"), pytest.param("a[x]b", id="inside-name")],
)
@pytest.mark.usefixtures("pipx_temp_env")
def test_install_inline_script_from_bracketed_directory(inline_script: Path, directory: str) -> None:
    (script_dir := inline_script.parent / directory).mkdir()
    script: Final[Path] = inline_script.rename(script_dir / inline_script.name)

    assert (
        run_pipx_cli(["install", str(script)]),
        run_pipx_cli(["reinstall", "hello"]),
        PipxMetadata(CTX.venvs / "hello").main_package.package_or_url,
    ) == (0, 0, str(script.resolve()))


@pytest.mark.usefixtures("pipx_temp_env")
def test_install_inline_script_from_unexpanded_home(inline_script: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("HOME", str(inline_script.parent))
    monkeypatch.setenv("USERPROFILE", str(inline_script.parent))

    assert not run_pipx_cli(["install", f"~/{inline_script.name}"])


@pytest.mark.usefixtures("pipx_temp_env")
def test_install_inline_script_app_override(inline_script: Path) -> None:
    assert not run_pipx_cli(["install", "--app", "greet", str(inline_script)])

    assert (CTX.bin_dir / app_name("greet")).is_file()


@pytest.mark.usefixtures("pipx_temp_env")
def test_install_inline_script_url(inline_script: Path, mocker: MockerFixture) -> None:
    response: Final[MockType] = mocker.MagicMock(
        length=0,
        **{
            "read.return_value": inline_script.read_bytes(),
            "headers.get_content_charset.return_value": "utf-8",
        },
    )
    response.__enter__.return_value = response
    mocker.patch("pipx.script._urlopen", autospec=True, return_value=response)

    assert not run_pipx_cli(["install", "https://example.invalid/hello.py"])

    assert (CTX.bin_dir / app_name("hello")).is_file()


@pytest.mark.usefixtures("pipx_temp_env")
def test_install_inline_script_url_error(mocker: MockerFixture, capsys: pytest.CaptureFixture[str]) -> None:
    mocker.patch("pipx.script._urlopen", autospec=True, side_effect=OSError("unavailable"))

    assert run_pipx_cli(["install", "--output", "json", "https://example.invalid/hello.py"])

    failure: Final[str] = json.loads(capsys.readouterr().out)["errors"][0]["message"]
    assert ("Unable to read script" in " ".join(failure.split()), (CTX.venvs / "hello").exists()) == (
        True,
        False,
    )


@pytest.mark.usefixtures("pipx_temp_env")
def test_install_inline_script_rolls_back_without_metadata(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    script: Final[Path] = tmp_path / "plain.py"
    script.write_text("print('hello')\n", encoding="utf-8")

    assert run_pipx_cli(["install", "--output", "json", str(script)])

    failure: Final[str] = json.loads(capsys.readouterr().out)["errors"][0]["message"]
    assert ("has no PEP 723" in " ".join(failure.split()), (CTX.venvs / "plain").exists()) == (True, False)


@pytest.mark.usefixtures("pipx_temp_env")
def test_install_inline_script_rolls_back_obsolete_metadata(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    script: Final[Path] = tmp_path / "obsolete.py"
    script.write_text("# /// pyproject\n# dependencies = []\n# ///\n", encoding="utf-8")

    assert run_pipx_cli(["install", "--output", "json", str(script)])

    failure: Final[str] = json.loads(capsys.readouterr().out)["errors"][0]["message"]
    assert ("obsolete" in failure, (CTX.venvs / "obsolete").exists()) == (True, False)


@pytest.mark.parametrize(
    "backend",
    [
        pytest.param("pip", id="pip"),
        pytest.param("uv", id="uv", marks=pytest.mark.skipif(shutil.which("uv") is None, reason="uv is not installed")),
    ],
)
@pytest.mark.usefixtures("pipx_temp_env")
def test_install_inline_script_from_pylock(
    inline_script: Path, make_pylock: Callable[[str, str], Path], backend: str
) -> None:
    lock_file: Final[Path] = make_pylock("pycowsay", "0.0.0.2")

    assert not run_pipx_cli(["install", "--backend", backend, "--lock", str(lock_file), str(inline_script)])

    metadata: Final[PackageInfo] = PipxMetadata(CTX.venvs / "hello").main_package
    assert (metadata.lock_file, (CTX.bin_dir / app_name("hello")).is_file()) == (lock_file.resolve(), True)


@pytest.mark.usefixtures("pipx_temp_env")
def test_force_install_changes(capsys: pytest.CaptureFixture[str], empty_project: Path, tmp_path: Path) -> None:
    with _served_archive_spec(empty_project) as package_spec:
        assert not run_pipx_cli(["install", package_spec])
    assert "0.1.0" in capsys.readouterr().out
    bumped_project: Final[Path] = tmp_path / "bumped_project"
    shutil.copytree(empty_project, bumped_project)
    pyproject: Final[Path] = bumped_project / "pyproject.toml"
    pyproject.write_text(
        pyproject.read_text(encoding="utf-8").replace('version = "0.1.0"', 'version = "0.2.0"'), encoding="utf-8"
    )

    assert not run_pipx_cli(["install", str(bumped_project), "--force"])

    assert "0.1.0" not in capsys.readouterr().out


@pytest.mark.usefixtures("pipx_temp_env")
def test_force_install_changes_editable(empty_project: Path, capsys: pytest.CaptureFixture[str]) -> None:
    assert not run_pipx_cli(["install", "--editable", empty_project.as_posix()])
    assert "empty-project" in capsys.readouterr().out

    assert not run_pipx_cli(["install", "--editable", empty_project.as_posix(), "--force"])

    assert "Installing to existing venv 'empty-project'" in capsys.readouterr().out


@pytest.mark.usefixtures("pipx_temp_env")
def test_install_multiple_packages_preserves_editable_for_local_package(empty_project: Path) -> None:
    assert (
        run_pipx_cli(["install", PKG["pycowsay"]["spec"], empty_project.as_posix(), "--editable"]),
        PipxMetadata(CTX.venvs / "empty-project").main_package.pip_args,
    ) == (0, ["--editable"])


@pytest.mark.usefixtures("pipx_temp_env")
def test_preinstall(caplog: pytest.LogCaptureFixture) -> None:
    assert not run_pipx_cli(["install", "--preinstall", "black", "nox"])
    assert "black" in caplog.text


@pytest.mark.parametrize(
    "backend",
    [
        pytest.param("pip", id="pip"),
        pytest.param("uv", id="uv", marks=pytest.mark.skipif(shutil.which("uv") is None, reason="needs uv")),
    ],
)
@pytest.mark.usefixtures("pipx_temp_env")
def test_preinstall_uses_relative_find_links(
    package_cache_dir: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, backend: str
) -> None:
    write_wheel(tmp_path / "preinstall-wheels", "offline_preinstall", "1.0")
    monkeypatch.chdir(tmp_path)

    assert not run_pipx_cli([
        "install",
        "--backend",
        backend,
        "--preinstall",
        "offline-preinstall",
        f"--pip-args=--no-index --find-links='{package_cache_dir}' --find-links=preinstall-wheels",
        "pycowsay",
    ])

    assert Venv(CTX.venvs / "pycowsay").has_package("offline-preinstall")


@pytest.mark.parametrize(
    ("backend", "variable"),
    [
        pytest.param("pip", "PIP_FIND_LINKS", id="pip"),
        pytest.param("pip", "PIP_find-links", id="pip-lowercase-and-hyphen"),
        pytest.param(
            "uv", "UV_FIND_LINKS", id="uv", marks=pytest.mark.skipif(shutil.which("uv") is None, reason="needs uv")
        ),
    ],
)
@pytest.mark.usefixtures("pipx_temp_env")
def test_install_uses_relative_find_links_from_the_environment(
    dotted_app_wheel: Path,
    package_cache_dir: Path,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    *,
    backend: str,
    variable: str,
) -> None:
    wheel_dir: Final[Path] = tmp_path / "wheels"
    wheel_dir.mkdir()
    dotted_app_wheel.rename(wheel_dir / dotted_app_wheel.name)
    shutil.copy(max(package_cache_dir.glob("pip-*.whl")), wheel_dir)
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv(variable, "./wheels")

    assert not run_pipx_cli([
        "install",
        "--backend",
        backend,
        "--pip-args=--no-index",
        "foo-bar-x",
    ])
    assert (CTX.bin_dir / app_name("tool3.12")).is_file()


@pytest.mark.usefixtures("pipx_temp_env")
def test_preinstall_cooldown(package_cache_dir: Path, caplog: pytest.LogCaptureFixture) -> None:
    assert not run_pipx_cli([
        "install",
        "--preinstall",
        PKG["black"]["spec"],
        "--cooldown",
        "7",
        f"--pip-args=--no-index --find-links={package_cache_dir}",
        PKG["nox"]["spec"],
    ])

    assert (
        sum("--uploaded-prior-to P7D" in line and str(CTX.venvs / "nox") in line for line in caplog.text.splitlines()),
        PipxMetadata(CTX.venvs / "nox").main_package.cooldown_days,
    ) == (2, 7)


@pytest.mark.usefixtures("pipx_temp_env")
def test_preinstall_multiple(caplog: pytest.LogCaptureFixture) -> None:
    assert not run_pipx_cli(["install", "--preinstall", "chardet", "--preinstall", "colorama", PKG["pycowsay"]["spec"]])
    assert ("chardet" in caplog.text, "colorama" in caplog.text) == (True, True)


@pytest.mark.usefixtures("pipx_temp_env")
def test_preinstall_records_specs_in_order() -> None:
    assert not run_pipx_cli([
        "install",
        "--preinstall",
        "chardet",
        "--preinstall",
        "colorama",
        PKG["pycowsay"]["spec"],
    ])

    assert PipxMetadata(CTX.venvs / "pycowsay").main_package.preinstall_packages == ["chardet", "colorama"]


@pytest.mark.usefixtures("pipx_temp_env")
def test_preinstall_specific_version(caplog: pytest.LogCaptureFixture) -> None:
    assert not run_pipx_cli(["install", "--preinstall", "black==22.8.0", "nox"])
    assert "black==22.8.0" in caplog.text


@pytest.mark.usefixtures("pipx_temp_env", "pipx_session_shared_dir")
def test_do_not_wait_for_input(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("PIP_INDEX_URL", "http://127.0.0.1:8080/simple")
    # pip otherwise retries the refused connection five times with backoff
    monkeypatch.setenv("PIP_RETRIES", "0")
    assert run_pipx_cli(["install", "pycowsay"])


@pytest.mark.usefixtures("pipx_temp_env")
def test_passed_python_and_force_flag_warning(capsys: pytest.CaptureFixture[str]) -> None:
    assert not run_pipx_cli(["install", PKG["pycowsay"]["spec"]])

    assert not run_pipx_cli(["install", "--python", sys.executable, "--force", PKG["pycowsay"]["spec"]])

    assert "pipx ignores --python when you pass --force." in capsys.readouterr().out


@pytest.mark.parametrize(
    "setup_commands",
    [
        pytest.param([["install", PKG["pycowsay"]["spec"]]], id="existing"),
        pytest.param([], id="new"),
    ],
)
@pytest.mark.usefixtures("pipx_temp_env")
def test_force_flag_without_python_does_not_warn(
    capsys: pytest.CaptureFixture[str], setup_commands: list[list[str]]
) -> None:
    for command in setup_commands:
        assert not run_pipx_cli(command)

    assert not run_pipx_cli(["install", PKG["pycowsay"]["spec"], "--force"])

    assert "pipx ignores --python when you pass --force." not in capsys.readouterr().out


@pytest.mark.usefixtures("pipx_temp_env")
def test_force_install_python_warning_suggests_reinstall_of_environment(
    capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("COLUMNS", "40")
    assert not run_pipx_cli(["install", PKG["pycowsay"]["spec"]])
    capsys.readouterr()

    assert not run_pipx_cli(["install", "--force", "--python", sys.executable, PKG["pycowsay"]["spec"]])

    assert f"pipx reinstall pycowsay --python {sys.executable}" in capsys.readouterr().out.splitlines()


@SKIP_IF_WINDOWS
@pytest.mark.parametrize("locked", [pytest.param(False, id="plain"), pytest.param(True, id="locked")])
@pytest.mark.usefixtures("pipx_temp_env")
def test_force_install_keeps_existing_interpreter(
    tmp_path: Path, make_pylock: Callable[[str, str], Path], locked: bool
) -> None:
    lock_args: Final[dict[bool, list[str]]] = {False: [], True: ["--lock", str(make_pylock("pycowsay", "0.0.0.2"))]}
    assert not run_pipx_cli(["install", *lock_args[locked], PKG["pycowsay"]["spec"]])
    venv_dir: Final[Path] = CTX.venvs / "pycowsay"
    recorded: Final[Path | None] = PipxMetadata(venv_dir).source_interpreter
    (other_python := tmp_path / "python-other").symlink_to(sys.executable)

    assert not run_pipx_cli(["install", "--force", "--python", str(other_python), PKG["pycowsay"]["spec"]])

    assert PipxMetadata(venv_dir).source_interpreter == recorded


@pytest.mark.parametrize(
    ("python_version", "fetch_flag", "expect_deprecation"),
    [
        pytest.param("3.0", "--fetch-python=missing", False, id="3.0-fetch-python-missing"),
        pytest.param("3.1", "--fetch-python=missing", False, id="3.1-fetch-python-missing"),
        pytest.param("3.0", "--fetch-missing-python", True, id="3.0-deprecated-flag"),
    ],
)
@pytest.mark.usefixtures("mocked_github_api")
def test_install_fetch_missing_python_invalid(
    capsys: pytest.CaptureFixture[str], python_version: str, fetch_flag: str, expect_deprecation: bool
) -> None:
    assert run_pipx_cli(["install", "--python", python_version, fetch_flag, "pycowsay"])
    captured = capsys.readouterr()
    assert (
        f"No executable for the provided Python version '{python_version}' found" in captured.out,
        "--fetch-missing-python is deprecated" in captured.err,
    ) == (True, expect_deprecation)


@pytest.mark.parametrize(
    ("fetch_args", "fetch_env"),
    [
        pytest.param(["--fetch-python=always"], {}, id="flag"),
        pytest.param([], {"PIPX_FETCH_PYTHON": "always"}, id="environment"),
    ],
)
@pytest.mark.usefixtures("pipx_temp_env")
def test_install_fetch_python_always_without_python_uses_default(
    fetch_args: list[str], fetch_env: dict[str, str]
) -> None:
    result: Final[subprocess.CompletedProcess[str]] = subprocess.run(
        [sys.executable, "-m", "pipx", "install", *fetch_args, PKG["pycowsay"]["spec"]],
        env=pipx_subprocess_env() | fetch_env,
        capture_output=True,
        text=True,
        check=False,
    )

    assert result.returncode == 0, result.stderr or result.stdout
    assert (
        PipxMetadata(CTX.venvs / "pycowsay").python_version,
        list(CTX.standalone_python_cachedir.glob("[0-9]*")),
    ) == (f"Python {platform.python_version()}", [])


@pytest.mark.usefixtures("pipx_temp_env")
def test_install_run_in_separate_directory(
    caplog: pytest.LogCaptureFixture,
    capsys: pytest.CaptureFixture[str],
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    monkeypatch.chdir(tmp_path)
    Path("argparse.py").touch()

    install_packages(capsys, caplog, ["pycowsay"], ["pycowsay"])


@SKIP_IF_WINDOWS
@pytest.mark.parametrize(
    "python_version",
    [
        pytest.param(str(sys.version_info.major), id="major"),
        pytest.param(f"{sys.version_info.major}.{sys.version_info.minor}", id="major-minor"),
        pytest.param(
            f"{sys.version_info.major}.{sys.version_info.minor}.{sys.version_info.micro}",
            id="major-minor-micro",
        ),
    ],
)
@pytest.mark.usefixtures("pipx_temp_env")
def test_install_python_command_version(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str], python_version: str
) -> None:
    monkeypatch.setenv("PATH", os.environ["PATH_ORIG"])
    assert not run_pipx_cli(["install", "--python", python_version, "--verbose", "pycowsay"])
    assert python_version in capsys.readouterr().out


@SKIP_IF_WINDOWS
@pytest.mark.usefixtures("pipx_temp_env")
def test_install_python_command_version_invalid(capsys: pytest.CaptureFixture[str]) -> None:
    assert run_pipx_cli(["install", "--python", "3.x", "--verbose", "pycowsay"])
    assert "Invalid Python version: 3.x" in capsys.readouterr().err


@SKIP_IF_WINDOWS
@pytest.mark.usefixtures("pipx_temp_env")
def test_install_python_command_version_unsupported(capsys: pytest.CaptureFixture[str]) -> None:
    python_version: Final[str] = f"{sys.version_info.major}.{sys.version_info.minor}.{sys.version_info.micro}.dev"
    assert run_pipx_cli(["install", "--python", python_version, "--verbose", "pycowsay"])
    assert f"Unsupported Python version: {python_version}" in capsys.readouterr().err


@SKIP_IF_WINDOWS
@pytest.mark.usefixtures("pipx_temp_env")
def test_install_python_command_version_missing(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.setenv("PATH", os.environ["PATH_ORIG"])
    python_version: Final[str] = f"{sys.version_info.major + 99}.{sys.version_info.minor}"
    assert run_pipx_cli(["install", "--python", python_version, "--verbose", "pycowsay"])
    assert f"Command `python{python_version}` was not found" in capsys.readouterr().err


@SKIP_IF_WINDOWS
@pytest.mark.usefixtures("pipx_temp_env")
def test_install_python_command_version_micro_mismatch(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.setenv("PATH", os.environ["PATH_ORIG"])
    python_version: Final[str] = f"{sys.version_info.major}.{sys.version_info.minor}.{sys.version_info.micro + 1}"
    assert not run_pipx_cli(["install", "--python", python_version, "--verbose", "pycowsay"])
    assert (
        f"It may not match the specified version {python_version} at the micro/patch level" in capsys.readouterr().err
    )


@SKIP_IF_WINDOWS
@pytest.mark.usefixtures("pipx_temp_env")
def test_global_flag_before_subcommand_rejected(capsys: pytest.CaptureFixture[str]) -> None:
    with pytest.raises(SystemExit) as exc_info:
        run_pipx_cli(["--global", "install", "pycowsay"])

    assert (exc_info.value.code, "unrecognized arguments: --global" in capsys.readouterr().err) == (2, True)


@pytest.mark.parametrize(
    "flag",
    [
        pytest.param("--global", marks=SKIP_IF_WINDOWS, id="global"),
        pytest.param("--skip-maintenance", id="skip-maintenance"),
        pytest.param("--verbose", id="verbose"),
        pytest.param("--quiet", id="quiet"),
    ],
)
@pytest.mark.parametrize(
    ("group", "subcommand"),
    [
        pytest.param("manifest", ["sync", "pipx.toml"], id="manifest"),
        pytest.param("interpreter", ["prune"], id="interpreter"),
        pytest.param("cache", ["purge"], id="cache"),
    ],
)
@pytest.mark.usefixtures("pipx_temp_env")
def test_shared_flag_before_nested_subcommand_rejected(
    capsys: pytest.CaptureFixture[str], group: str, subcommand: list[str], flag: str
) -> None:
    # the subcommand's namespace used to overwrite the flag parsed by the group parser, silently dropping it
    with pytest.raises(SystemExit) as exc_info:
        run_pipx_cli([group, flag, *subcommand])

    assert (exc_info.value.code, f"unrecognized arguments: {flag}" in capsys.readouterr().err) == (2, True)


@pytest.mark.usefixtures("pipx_temp_env")
def test_install_quiet_flag(capsys: pytest.CaptureFixture[str]) -> None:
    assert not run_pipx_cli(["install", "--quiet", "--quiet", "pycowsay"])
    captured = capsys.readouterr()
    assert (
        "installed package" in captured.out,
        "These apps are now" in captured.out,
        "done!" in captured.out,
        "done!" in captured.err,
    ) == (False, False, False, False)


@pytest.mark.usefixtures("pipx_temp_env")
def test_install_json(capsys: pytest.CaptureFixture[str]) -> None:
    assert not run_pipx_cli(["install", "--output", "json", "pycowsay"])

    metadata: Final[PipxMetadata] = PipxMetadata(CTX.venvs / "pycowsay")
    captured = capsys.readouterr()
    assert (json.loads(captured.out), captured.err) == (
        {
            "command": ["install"],
            "data": {
                "packages": [
                    {
                        "environment": "pycowsay",
                        "location": str(CTX.venvs / "pycowsay"),
                        "package": "pycowsay",
                        "version": "0.0.0.2",
                        "interpreter": metadata.python_version,
                        "backend": metadata.backend,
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
def test_install_json_reports_existing(capsys: pytest.CaptureFixture[str]) -> None:
    assert not run_pipx_cli(["install", "pycowsay"])
    capsys.readouterr()

    assert not run_pipx_cli(["install", "--output", "json", "pycowsay"])

    captured = capsys.readouterr()
    assert (json.loads(captured.out), captured.err) == (
        {
            "command": ["install"],
            "data": {
                "packages": [],
                "skipped": [
                    {
                        "environment": "pycowsay",
                        "package": "pycowsay",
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


@pytest.mark.usefixtures("pipx_temp_env")
def test_install_json_reports_invalid_option(capsys: pytest.CaptureFixture[str]) -> None:
    assert run_pipx_cli(["install", "--output", "json", "--upgrade-strategy", "eager", "pycowsay"])

    captured = capsys.readouterr()
    assert (json.loads(captured.out), captured.err) == (
        {
            "command": ["install"],
            "data": {"packages": [], "skipped": []},
            "errors": [
                {
                    "code": "package_install_failed",
                    "environment": "pycowsay",
                    "message": "--upgrade-strategy requires --upgrade",
                    "package": None,
                }
            ],
            "exit_code": 1,
            "pipx_result_version": "1",
            "status": "error",
        },
        "",
    )


@pytest.mark.usefixtures("pipx_temp_env")
def test_install_json_attributes_name_resolution_failure(
    empty_project: Path, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    missing: Final[Path] = tmp_path / "missing.whl"

    assert run_pipx_cli(["install", "--output", "json", str(empty_project), str(missing)])

    captured = capsys.readouterr()
    assert (json.loads(captured.out)["errors"][0]["environment"], captured.err) == (str(missing), "")


@pytest.mark.usefixtures("pipx_temp_env")
def test_install_json_reports_missing_app(capsys: pytest.CaptureFixture[str]) -> None:
    assert run_pipx_cli(["install", "--output", "json", "--app", "missing", "pycowsay"])

    captured = capsys.readouterr()
    assert (
        json.loads(captured.out),
        captured.err,
        (CTX.venvs / "pycowsay").exists(),
    ) == (
        {
            "command": ["install"],
            "data": {"packages": [], "skipped": []},
            "errors": [
                {
                    "code": "package_install_failed",
                    "environment": "pycowsay",
                    "message": "Package pycowsay does not provide expected app missing. Available apps: pycowsay.",
                    "package": None,
                }
            ],
            "exit_code": 1,
            "pipx_result_version": "1",
            "status": "error",
        },
        "",
        False,
    )


@pytest.mark.usefixtures("pipx_temp_env")
def test_install_json_reports_existing_upgrade_failure(capsys: pytest.CaptureFixture[str]) -> None:
    assert not run_pipx_cli(["install", "--suffix=-x", "pycowsay"])
    capsys.readouterr()

    assert run_pipx_cli(["install", "--output", "json", "--upgrade", "--app", "missing", "--suffix=-x", "pycowsay"])

    captured = capsys.readouterr()
    assert (json.loads(captured.out)["errors"], captured.err) == (
        [
            {
                "code": "package_install_failed",
                "environment": "pycowsay-x",
                "message": "Package pycowsay does not provide expected app missing. Available apps: pycowsay.",
                "package": None,
            }
        ],
        "",
    )


@pytest.mark.usefixtures("pipx_temp_env")
def test_install_keyboard_interrupt_removes_environment(mocker: MockerFixture) -> None:
    mocker.patch.object(Venv, "install_package", autospec=True, side_effect=KeyboardInterrupt)

    assert (
        run_pipx_cli(["install", "pycowsay"]),
        (CTX.venvs / "pycowsay").exists(),
    ) == (1, False)


@pytest.mark.usefixtures("pipx_temp_env")
def test_install_error_removes_environment(mocker: MockerFixture) -> None:
    mocker.patch.object(Venv, "install_package", autospec=True, side_effect=RuntimeError("failed"))

    with pytest.raises(RuntimeError, match="failed"):
        run_pipx_cli(["install", "pycowsay"])
    assert not (CTX.venvs / "pycowsay").exists()


@pytest.mark.usefixtures("pipx_temp_env")
def test_install_killed_before_recording_leaves_environment_unfinished(mocker: MockerFixture) -> None:
    # no handler rolls a kill back, which SystemExit stands in for
    mocker.patch.object(Venv, "install_package", autospec=True, side_effect=SystemExit(1))

    with pytest.raises(SystemExit):
        run_pipx_cli(["install", "pycowsay"])

    assert (CTX.venvs / "pycowsay" / "pipx_unfinished_v2").is_file()


@pytest.mark.usefixtures("pipx_temp_env")
def test_install_leaves_recorded_environment_finished() -> None:
    assert not run_pipx_cli(["install", "pycowsay"])

    assert not (CTX.venvs / "pycowsay" / "pipx_unfinished_v2").exists()


@pytest.mark.usefixtures("pipx_ultra_temp_env")
def test_install_skip_maintenance_without_index(
    capsys: pytest.CaptureFixture[str], package_cache_dir: Path, tmp_path: Path
) -> None:
    (wheelhouse := tmp_path / "wheelhouse").mkdir()
    wheel: Final[str | Path] = shutil.copy2(next(package_cache_dir.glob("pycowsay-*.whl")), wheelhouse)
    shutil.copy2(next(package_cache_dir.glob("pip-26.2.2-*.whl")), wheelhouse)

    assert not run_pipx_cli([
        "install",
        "--skip-maintenance",
        str(wheel),
        f"--pip-args=--no-index --find-links={wheelhouse}",
    ])

    assert (
        "installed package pycowsay" in capsys.readouterr().out,
        shared_libs_auto_upgrade_disabled(),
    ) == (True, False)


@pytest.mark.usefixtures("pipx_temp_env")
def test_install_json_failure_reports_environment_without_url_credentials(capsys: pytest.CaptureFixture[str]) -> None:
    spec: Final[str] = "http://u:s3cr3ttok@127.0.0.1:9/tool-1.0-py3-none-any.whl"

    assert run_pipx_cli(["install", "--output", "json", "--upgrade-strategy", "eager", spec])

    assert json.loads(capsys.readouterr().out)["errors"][0]["environment"] == redact_url_credentials(spec)


@pytest.mark.skipif(shutil.which("uv") is None, reason="needs uv")
@pytest.mark.usefixtures("pipx_temp_env")
def test_uv_installs_a_dependency_from_the_selected_local_workspace(
    make_project_with_dependency: Callable[[str], Path], package_cache_dir: Path
) -> None:
    project: Final[Path] = make_project_with_dependency("workspace-helper")
    wheel: Final[Path] = write_wheel(project / "dist", "workspace_helper", "2.0")
    with (project / "pyproject.toml").open("a", encoding="utf-8") as file:
        file.write(f'\n[tool.uv.workspace]\n[tool.uv.sources]\nworkspace-helper = {{ path = "dist/{wheel.name}" }}\n')

    assert not run_pipx_cli([
        "install",
        "--backend",
        "uv",
        f"--pip-args=--no-index --find-links={package_cache_dir.as_uri()}",
        str(project),
    ])
    assert Venv(CTX.venvs / "empty-project").has_package("workspace-helper")
