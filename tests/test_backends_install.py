from __future__ import annotations

import shutil
import subprocess
import sys
from typing import TYPE_CHECKING, Final

import pytest
from packaging.version import Version

from harness import run_pipx_cli, write_wheel
from pipx.backends.uv import resolve_uv_binary
from pipx.paths import CTX
from pipx.pipx_metadata_file import PipxMetadata

if TYPE_CHECKING:
    from pathlib import Path

_REQUIRES_UV: Final[pytest.MarkDecorator] = pytest.mark.skipif(
    shutil.which("uv") is None, reason="uv binary not on PATH; skipping uv integration smoke"
)


def test_install_pip_with_uv_backend_errors(capsys: pytest.CaptureFixture[str]) -> None:
    exit_code: Final[int] = run_pipx_cli(["install", "pip", "--backend", "uv"])

    assert (
        exit_code,
        "'pip' package cannot be installed or exposed via the uv backend" in capsys.readouterr().err,
    ) == (1, True)


@_REQUIRES_UV
@pytest.mark.usefixtures("pipx_temp_env")
def test_uv_backend_install_index_url_beats_uv_default_index(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, pipx_local_pypiserver: str
) -> None:
    monkeypatch.setenv("UV_DEFAULT_INDEX", tmp_path.as_uri())

    assert run_pipx_cli(["install", "pycowsay", "--backend", "uv", "--index-url", pipx_local_pypiserver]) == 0


@_REQUIRES_UV
@pytest.mark.usefixtures("pipx_temp_env")
def test_uv_backend_install_reads_config_from_explicit_directory(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    directory: Final[Path] = tmp_path / "project folder"
    index: Final[Path] = directory / "simple"
    wheel: Final[Path] = write_wheel(index / "mytool", "mytool", "1.0")
    wheel.with_name("index.html").write_text(f'<a href="{wheel.name}">{wheel.name}</a>', encoding="utf-8")
    (directory / "pyproject.toml").write_text('[project]\nname = "config-test"\nversion = "1"\n', encoding="utf-8")
    (directory / "uv.toml").write_text(f'[[index]]\nurl = "{index.as_uri()}"\ndefault = true\n', encoding="utf-8")
    for variable in ("UV_DEFAULT_INDEX", "UV_INDEX_URL", "UV_INDEX", "UV_EXTRA_INDEX_URL"):
        monkeypatch.delenv(variable, raising=False)
    monkeypatch.setenv("UV_OFFLINE", "1")

    assert not run_pipx_cli(["install", "--backend", "uv", "mytool", f'--pip-args=--directory="{directory}"'])

    assert PipxMetadata(CTX.venvs / "mytool").main_package.package_version == "1.0"


@_REQUIRES_UV
@pytest.mark.usefixtures("pipx_temp_env")
def test_uv_uses_a_bare_directory_index_from_the_calling_directory(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    wheel: Final[Path] = write_wheel(tmp_path / "shelf" / "mytool", "mytool", "1.0")
    wheel.with_name("index.html").write_text(f'<a href="{wheel.name}">{wheel.name}</a>', encoding="utf-8")
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("UV_DEFAULT_INDEX", "shelf")
    monkeypatch.setenv("UV_OFFLINE", "1")

    assert not run_pipx_cli(["install", "--backend", "uv", "mytool"])
    assert PipxMetadata(CTX.venvs / "mytool").main_package.package_version == "1.0"


@pytest.fixture
def uv_supports_named_indexes() -> None:
    if Version(subprocess.check_output([resolve_uv_binary(), "--version"], text=True).split()[1]) < Version("0.12.5"):
        pytest.skip("uv added index selection by name in 0.12.5")


@_REQUIRES_UV
@pytest.mark.usefixtures("pipx_temp_env", "uv_supports_named_indexes")
def test_uv_installs_from_a_configured_index_selected_by_name(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    index: Final[Path] = tmp_path / "simple"
    wheel: Final[Path] = write_wheel(index / "mytool", "mytool", "1.0")
    wheel.with_name("index.html").write_text(f'<a href="{wheel.name}">{wheel.name}</a>', encoding="utf-8")
    config: Final[Path] = tmp_path / "uv.toml"
    config.write_text(f'[[index]]\nname = "shelf"\nurl = "{index.as_uri()}"\nexplicit = true\n', encoding="utf-8")
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("UV_CONFIG_FILE", "uv.toml")
    monkeypatch.setenv("UV_DEFAULT_INDEX", "shelf")
    monkeypatch.setenv("UV_OFFLINE", "1")

    assert not run_pipx_cli(["install", "--backend", "uv", "mytool"])
    assert PipxMetadata(CTX.venvs / "mytool").main_package.package_version == "1.0"


@pytest.fixture
def uv_installed_pycowsay(
    pipx_temp_env: None,  # ruff:ignore[unused-function-parameter]  # the temp env must be active while installing
    capsys: pytest.CaptureFixture[str],
) -> Path:
    exit_code: Final[int] = run_pipx_cli(["install", "pycowsay", "--backend", "uv", "--python", sys.executable])
    assert exit_code == 0, capsys.readouterr().err
    return CTX.venvs / "pycowsay" / "pipx_metadata.json"


@_REQUIRES_UV
@pytest.mark.parametrize("form", [pytest.param("path", id="path"), pytest.param("url", id="file-url")])
@pytest.mark.usefixtures("pipx_temp_env")
def test_uv_backend_refuses_a_local_wheel_under_a_hash_in_the_path(
    tmp_path: Path, capsys: pytest.CaptureFixture[str], form: str
) -> None:
    wheel: Final[Path] = write_wheel(tmp_path / "release #1", "demo", "1.0")

    spec: Final[str] = {"path": str(wheel), "url": wheel.as_uri()}[form]
    assert run_pipx_cli(["install", "--backend", "uv", spec]) == 1

    error: Final[str] = " ".join(capsys.readouterr().err.split())
    assert ("Use --backend pip." in error, (CTX.venvs / "demo").exists()) == (True, False)
    assert not run_pipx_cli(["install", "--backend", "pip", spec])


@_REQUIRES_UV
def test_uv_backend_install_records_backend(uv_installed_pycowsay: Path) -> None:
    assert '"backend": "uv"' in uv_installed_pycowsay.read_text(encoding="utf-8")


@_REQUIRES_UV
@pytest.mark.usefixtures("uv_installed_pycowsay")
def test_uv_backend_install_lists_package(capsys: pytest.CaptureFixture[str]) -> None:
    exit_code: Final[int] = run_pipx_cli(["list", "--short"])

    assert (exit_code, "pycowsay" in capsys.readouterr().out) == (0, True)


@_REQUIRES_UV
def test_uv_backend_uninstall_removes_metadata(uv_installed_pycowsay: Path) -> None:
    assert (run_pipx_cli(["uninstall", "pycowsay"]), uv_installed_pycowsay.exists()) == (0, False)


@_REQUIRES_UV
@pytest.mark.usefixtures("pipx_temp_env")
def test_uv_backend_force_install_existing() -> None:
    command: Final[list[str]] = ["install", "pycowsay", "--backend", "uv"]
    assert run_pipx_cli(command) == 0
    assert run_pipx_cli([*command, "--force"]) == 0


@_REQUIRES_UV
@pytest.mark.usefixtures("pipx_temp_env")
def test_uv_backend_install_ignores_uv_toml_above_venv() -> None:
    # uv fails on a malformed config file it discovers, so success proves it never read the one above its cwd
    CTX.venvs.mkdir(parents=True, exist_ok=True)
    (CTX.venvs / "uv.toml").write_text("index-url = [\n")

    assert run_pipx_cli(["install", "pycowsay", "--backend", "uv"]) == 0


@_REQUIRES_UV
@pytest.mark.usefixtures("pipx_temp_env")
def test_uv_backend_install_reads_user_uv_toml(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    # uv fails on a malformed config file it reads, so the failure proves it still loads the user's own config
    user_config: Final[Path] = tmp_path / "xdg" / "uv" / "uv.toml"
    user_config.parent.mkdir(parents=True)
    user_config.write_text("index-url = [\n")
    # uv's user config directory is XDG_CONFIG_HOME on Unix and APPDATA on Windows
    for variable in ("XDG_CONFIG_HOME", "APPDATA"):
        monkeypatch.setenv(variable, str(user_config.parent.parent))

    assert (run_pipx_cli(["install", "pycowsay", "--backend", "uv"]), str(user_config) in capsys.readouterr().err) == (
        1,
        True,
    )
