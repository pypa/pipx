from __future__ import annotations

import shutil
import sys
from types import MappingProxyType
from typing import TYPE_CHECKING, Final

import pytest
from flit_core.wheel import make_wheel_in

from harness import SKIP_IF_WINDOWS, run_pipx_cli
from pipx.commands import common
from pipx.paths import CTX
from pipx.pipx_metadata_file import PipxMetadata

if TYPE_CHECKING:
    from collections.abc import Callable
    from pathlib import Path

    from pytest_mock import MockerFixture

    from pipx.pipx_metadata_file import PackageInfo

_SECTIONS: Final[MappingProxyType[str, str]] = MappingProxyType({
    "bash-completion/completions": "local-completion",
    "zsh/site-functions": "_local-completion",
    "fish/vendor_completions.d": "local-completion.fish",
})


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
def test_install_selects_completion_only_dependency(
    copy_local_package: Callable[[str], Path],
    make_project_with_dependency: Callable[[str], Path],
    tmp_path: Path,
    backend: str,
) -> None:
    pyproject: Final[Path] = copy_local_package("local_completion") / "pyproject.toml"
    pyproject.write_text(
        pyproject.read_text(encoding="utf-8").replace('scripts.local-completion = "local_completion.main:main"\n', ""),
        encoding="utf-8",
    )
    dependency: Final[Path] = make_wheel_in(pyproject, tmp_path).file
    parent: Final[Path] = make_project_with_dependency(f"local-completion @ {dependency.as_uri()}")

    assert not run_pipx_cli([
        "install",
        str(make_wheel_in(parent / "pyproject.toml", tmp_path).file),
        "--backend",
        backend,
        "--include-resources-from",
        "Local_Completion",
    ])

    metadata: Final[PackageInfo] = PipxMetadata(CTX.venvs / "empty-project").main_package
    assert (
        metadata.exposure.include_resources_from,
        bool(metadata.resources.app_paths_of_dependencies),
        bool(metadata.resources.man_paths_of_dependencies),
        [(CTX.completion_dir / section / name).is_file() for section, name in _SECTIONS.items()],
    ) == (["local-completion"], False, False, [True] * len(_SECTIONS))


@pytest.mark.parametrize("section", [pytest.param(section, id=section) for section in _SECTIONS])
@pytest.mark.usefixtures("pipx_temp_env")
def test_install_exposes_the_completion_script(
    completion_wheel: str,
    section: str,
) -> None:
    assert not run_pipx_cli(["install", completion_wheel])

    exposed: Final[Path] = CTX.completion_dir / section / _SECTIONS[section]
    assert exposed.is_symlink() or exposed.is_file()


@pytest.fixture
def completion_wheel(local_completion_wheel: Path) -> str:
    return str(local_completion_wheel)


@pytest.mark.usefixtures("pipx_temp_env")
def test_list_shows_shell_completions(completion_wheel: str, capsys: pytest.CaptureFixture[str]) -> None:
    assert not run_pipx_cli(["install", completion_wheel])
    capsys.readouterr()
    (CTX.completion_dir / "bash-completion/completions/local-completion").unlink()

    assert not run_pipx_cli(["list"])
    output = capsys.readouterr().out
    assert output.splitlines()[-4:] == [
        "    Shell completions:",
        "      - fish/vendor_completions.d/local-completion.fish",
        "      - zsh/site-functions/_local-completion",
        "      - bash-completion/completions/local-completion (missing or pointing to unexpected location)",
    ]


@pytest.mark.usefixtures("pipx_temp_env")
def test_list_reports_completion_section_replaced_by_file(
    completion_wheel: str, capsys: pytest.CaptureFixture[str]
) -> None:
    assert not run_pipx_cli(["install", completion_wheel])
    capsys.readouterr()
    section: Final[Path] = CTX.completion_dir / "bash-completion/completions"
    (section / "local-completion").unlink()
    section.rmdir()
    section.touch()

    assert not run_pipx_cli(["list"])
    assert (
        "      - bash-completion/completions/local-completion (missing or pointing to unexpected location)\n"
        in capsys.readouterr().out
    )


@SKIP_IF_WINDOWS
@pytest.mark.usefixtures("pipx_temp_env")
def test_list_reports_completion_link_to_wrong_file(completion_wheel: str, capsys: pytest.CaptureFixture[str]) -> None:
    assert not run_pipx_cli(["install", completion_wheel])
    capsys.readouterr()
    link: Final[Path] = CTX.completion_dir / "bash-completion/completions/local-completion"
    other: Final[Path] = link.readlink().with_name("other-completion")
    other.touch()
    link.unlink()
    link.symlink_to(other)

    assert not run_pipx_cli(["list"])
    assert (
        "      - bash-completion/completions/local-completion (missing or pointing to unexpected location)\n"
        in capsys.readouterr().out
    )


@SKIP_IF_WINDOWS
@pytest.mark.usefixtures("pipx_temp_env")
def test_list_reports_completion_with_loop_in_source_path(
    completion_wheel: str, capsys: pytest.CaptureFixture[str], tmp_path: Path
) -> None:
    assert not run_pipx_cli(["install", completion_wheel])
    capsys.readouterr()
    link: Final[Path] = CTX.completion_dir / "bash-completion/completions/local-completion"
    source: Final[Path] = link.readlink()
    link.unlink()
    other: Final[Path] = tmp_path / source.name
    other.touch()
    link.symlink_to(other)
    source.unlink()
    source.parent.rmdir()
    source.parent.symlink_to(source.parent, target_is_directory=True)

    assert not run_pipx_cli(["list"])
    assert (
        "      - bash-completion/completions/local-completion (missing or pointing to unexpected location)\n"
        in capsys.readouterr().out
    )


@pytest.mark.usefixtures("pipx_temp_env")
def test_list_accepts_copied_completion(
    completion_wheel: str, capsys: pytest.CaptureFixture[str], mocker: MockerFixture
) -> None:
    with pytest.MonkeyPatch.context() as monkeypatch:
        monkeypatch.setattr(common, "can_symlink", mocker.create_autospec(common.can_symlink, return_value=False))
        assert not run_pipx_cli(["install", completion_wheel])
    capsys.readouterr()

    assert not run_pipx_cli(["list"])
    assert "      - bash-completion/completions/local-completion\n" in capsys.readouterr().out


@pytest.mark.usefixtures("pipx_temp_env")
def test_list_reports_copied_completion_without_source(
    completion_wheel: str, capsys: pytest.CaptureFixture[str], mocker: MockerFixture
) -> None:
    mocker.patch.object(common, "can_symlink", autospec=True, return_value=False)
    assert not run_pipx_cli(["install", completion_wheel])
    capsys.readouterr()
    (CTX.venvs / "local-completion/share/bash-completion/completions/local-completion").unlink()

    assert not run_pipx_cli(["list"])
    assert (
        "      - bash-completion/completions/local-completion (missing or pointing to unexpected location)\n"
        in capsys.readouterr().out
    )


@pytest.mark.usefixtures("pipx_temp_env")
def test_uninstall_removes_the_completion_scripts(completion_wheel: str) -> None:
    assert not run_pipx_cli(["install", completion_wheel])

    assert not run_pipx_cli(["uninstall", "local-completion"])

    assert not list(CTX.completion_dir.rglob("*local-completion*"))


@pytest.mark.usefixtures("pipx_temp_env")
def test_unexpose_removes_the_completion_scripts(completion_wheel: str) -> None:
    assert not run_pipx_cli(["install", completion_wheel])

    assert not run_pipx_cli(["unexpose", "local-completion"])

    assert not list(CTX.completion_dir.rglob("*local-completion*"))


@pytest.mark.usefixtures("pipx_temp_env")
def test_expose_restores_the_completion_scripts(completion_wheel: str) -> None:
    assert not run_pipx_cli(["install", completion_wheel])
    assert not run_pipx_cli(["unexpose", "local-completion"])

    assert not run_pipx_cli(["expose", "local-completion"])

    assert sorted(path.name for path in CTX.completion_dir.rglob("*local-completion*")) == sorted(_SECTIONS.values())


@pytest.mark.usefixtures("pipx_temp_env")
def test_expose_rejects_outside_completion(
    completion_wheel: str, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    assert not run_pipx_cli(["install", completion_wheel])
    assert not run_pipx_cli(["unexpose", "local-completion"])
    metadata: Final[PipxMetadata] = PipxMetadata(CTX.venvs / "local-completion")
    paths = metadata.main_package.resources.completion_paths
    path = paths[0]
    outside = tmp_path / path.parent.parent.name / path.parent.name / path.name
    outside.parent.mkdir(parents=True)
    outside.touch()
    paths[0] = outside
    metadata.write()

    assert run_pipx_cli(["expose", "local-completion"]) == 1

    assert "outside" in capsys.readouterr().err
    assert not list(CTX.completion_dir.rglob("*local-completion*"))


@pytest.mark.usefixtures("pipx_temp_env")
def test_reinstall_removes_a_stale_completion_link(completion_wheel: str) -> None:
    assert not run_pipx_cli(["install", completion_wheel])
    source: Final[Path] = CTX.venvs / "local-completion" / "share" / "bash-completion" / "completions" / "orphan"
    source.write_text("# orphan completion\n", encoding="utf-8")
    (orphan := CTX.completion_dir / "bash-completion" / "completions" / "orphan").symlink_to(source)

    assert not run_pipx_cli(["reinstall", "--python", sys.executable, "local-completion"])

    assert not orphan.exists()


@pytest.mark.usefixtures("pipx_temp_env")
def test_environment_reports_the_completion_dir(
    capsys: pytest.CaptureFixture[str],
) -> None:
    assert not run_pipx_cli(["environment", "--value", "PIPX_COMPLETION_DIR"])

    assert capsys.readouterr().out.strip() == str(CTX.completion_dir)
