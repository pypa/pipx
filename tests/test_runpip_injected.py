from __future__ import annotations

from typing import TYPE_CHECKING, Final

import pytest

from harness import run_pipx_cli, write_wheel
from pipx.paths import CTX
from pipx.pipx_metadata_file import PipxMetadata

if TYPE_CHECKING:
    from pathlib import Path


@pytest.mark.parametrize(
    ("mode", "expected_version"),
    [
        pytest.param("index", "2.0", id="index"),
        pytest.param("wheel", "2.0", id="wheel"),
        pytest.param("named-wheel", "2.0", id="named-wheel"),
        pytest.param("ignore-installed", "2.0", id="ignore-installed"),
        pytest.param("dry-run", "1.0", id="dry-run"),
        pytest.param("target", "1.0", id="target"),
    ],
)
@pytest.mark.usefixtures("pipx_temp_env")
def test_runpip_records_an_injected_package_installed_in_the_venv(
    tmp_path: Path, mode: str, expected_version: str
) -> None:
    old: Final[Path] = tmp_path / "old wheels"
    new: Final[Path] = tmp_path / "new wheels"
    write_wheel(old, "tool", "1.0")
    write_wheel(old, "plug", "1.0")
    write_wheel(new, "plug", "2.0")
    assert not run_pipx_cli(["install", "--backend", "pip", str(old / "tool-1.0-py3-none-any.whl")])
    assert not run_pipx_cli(["inject", f'--pip-args=--no-index --find-links "{old}"', "tool", "plug"])

    wheel: Final[Path] = new / "plug-2.0-py3-none-any.whl"
    named_wheel: Final[str] = f"plug @ {wheel.as_uri()}"
    args: Final[dict[str, list[str]]] = {
        "index": ["plug"],
        "wheel": [str(wheel)],
        "named-wheel": [named_wheel],
        "ignore-installed": ["--ignore-installed", "plug"],
        "dry-run": ["--dry-run", "plug"],
        "target": ["--target", str(tmp_path / "target"), "plug"],
    }
    assert not run_pipx_cli([
        "runpip",
        "tool",
        "install",
        "--upgrade",
        "--no-index",
        "--find-links",
        str(new),
        *args[mode],
    ])

    record = PipxMetadata(CTX.venvs / "tool").injected_packages["plug"]
    expected_source = {"wheel": str(wheel), "named-wheel": named_wheel}.get(mode, "plug")
    expected_index = {"1.0": old, "2.0": new}[expected_version]
    assert (record.package_version, record.package_or_url, record.pip_args) == (
        expected_version,
        expected_source,
        ["--no-index", "--find-links", str(expected_index)],
    )


@pytest.mark.usefixtures("pipx_temp_env")
def test_runpip_keeps_injected_editable_mode_when_the_index_changes(
    tmp_path: Path, empty_project: Path, empty_project_wheel: Path, package_cache_dir: Path
) -> None:
    tool: Final[Path] = write_wheel(tmp_path, "tool", "1.0")
    assert not run_pipx_cli(["install", "--backend", "pip", str(tool)])
    assert not run_pipx_cli(["inject", "tool", str(empty_project_wheel)])

    assert not run_pipx_cli([
        "runpip",
        "tool",
        "install",
        "--no-index",
        "--find-links",
        str(package_cache_dir),
        "-e",
        str(empty_project),
    ])

    record = PipxMetadata(CTX.venvs / "tool").injected_packages["empty-project"]
    assert (record.package_or_url, record.pip_args) == (
        str(empty_project.resolve()),
        ["--no-index", "--find-links", str(package_cache_dir.resolve()), "--editable"],
    )
