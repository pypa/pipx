from __future__ import annotations

import json
import os
import re
import shutil
import subprocess
import sys
from functools import partial
from pathlib import Path
from typing import TYPE_CHECKING, Final

import pytest
from packaging.utils import canonicalize_name

from harness import (
    SKIP_IF_WINDOWS,
    app_name,
    current_log_file,
    hold_first_venv_until_others_start,
    pipx_subprocess_env,
    run_pipx_cli,
)
from package_info import PKG
from pipx.commands import common
from pipx.paths import CTX
from pipx.pipx_metadata_file import PipxMetadata
from pipx.util import PipxError
from pipx.venv import Venv
from pipx.wrap import pipx_wrap

from harness import write_wheel  # isort: skip

if TYPE_CHECKING:
    from collections.abc import Callable

    from pytest_mock import MockerFixture, MockType

    from pipx.pipx_metadata_file import PackageInfo


def test_install_all_keeps_the_version_of_a_pinned_injection(
    tmp_path: Path, package_cache_dir: Path, make_snapshot: Callable[[list[list[str]]], Path]
) -> None:
    main_index: Final[Path] = tmp_path / "main"
    plugin_index: Final[Path] = tmp_path / "injections"
    write_wheel(main_index, "plugin", "2.0")
    write_wheel(plugin_index, "plugin", "1.0")
    for wheel in package_cache_dir.glob("pip-*.whl"):
        shutil.copy(wheel, main_index)
    app: Final[Path] = write_wheel(main_index, "mytool", "1.0", requires=("plugin>=1",))
    pip_args: Final[str] = f'--pip-args=--no-index --find-links="{plugin_index}"'
    snapshot: Final[Path] = make_snapshot([
        ["install", "--backend", "pip", str(app), f'--pip-args=--no-index --find-links="{main_index}"'],
        ["inject", "mytool", "plugin>=1", "--force", pip_args],
        ["pin", "mytool", "--injected-only"],
    ])
    write_wheel(plugin_index, "plugin", "2.0")
    write_wheel(plugin_index, "plugin", "1.0+local")

    assert not run_pipx_cli(["install-all", str(snapshot)])

    pinned = PipxMetadata(CTX.venvs / "mytool").injected_packages["plugin"]
    assert (pinned.pinned, pinned.package_version, pinned.package_or_url, pinned.pip_args) == (
        True,
        "1.0",
        "plugin>=1",
        ["--no-index", f"--find-links={plugin_index.resolve()}"],
    )


@pytest.mark.parametrize("backend", ["pip", "uv"])
def test_snapshot_binds_the_version_of_a_pinned_main_before_plugins(
    tmp_path: Path, make_snapshot: Callable[[list[list[str]]], Path], package_cache_dir: Path, backend: str
) -> None:
    app_index = tmp_path / "application"
    write_wheel(app_index, "tool", "1.0")
    for wheel in package_cache_dir.glob("pip-*.whl"):
        shutil.copy(wheel, app_index)
    plugin = write_wheel(tmp_path / "plugins", "plugin", "1.0", requires=("tool>=1",))
    snapshot = make_snapshot([
        ["install", "--backend", backend, "tool>=1", f"--pip-args=--no-index --find-links='{app_index}'"],
        ["inject", "tool", str(plugin)],
        ["pin", "tool"],
    ])
    write_wheel(app_index, "tool", "2.0")

    assert not run_pipx_cli(["install-all", str(snapshot)])

    record = PipxMetadata(CTX.venvs / "tool").main_package
    assert (record.package_or_url, record.package_version, record.pinned) == ("tool>=1", "1.0", True)


@pytest.mark.parametrize("backend", ["pip", "uv"])
@pytest.mark.parametrize(
    "rebuild",
    [
        pytest.param([], id="snapshot"),
        pytest.param([["reinstall", "--python", sys.executable, "tool"]], id="reinstall"),
        pytest.param([["inject", "--force", "tool", "tool"]], id="refresh-main"),
    ],
)
def test_rebuilt_injection_uses_its_recorded_source(
    tmp_path: Path, make_snapshot: Callable[[list[list[str]]], Path], backend: str, rebuild: list[list[str]]
) -> None:
    app_index: Final[Path] = tmp_path / "application"
    plugins: Final[Path] = tmp_path / "plugins"
    initial_plugin: Final[Path] = write_wheel(app_index, "plugin", "1.0")
    app: Final[Path] = write_wheel(app_index, "tool", "1.0", requires=("plugin",))
    write_wheel(plugins, "plugin", "1.0", requires=("helper",))
    write_wheel(plugins, "helper", "1.0")
    snapshot: Final[Path] = make_snapshot([
        ["install", "--backend", backend, str(app), f"--pip-args=--find-links='{app_index}'"],
        ["inject", "--force", "tool", "plugin", f"--pip-args=--no-index --find-links='{plugins}'"],
    ])

    initial_plugin.unlink()

    assert not run_pipx_cli(["install-all", str(snapshot)])
    assert not any(run_pipx_cli(command) for command in rebuild)

    venv_dir: Final[Path] = CTX.venvs / "tool"
    plugin: Final[PackageInfo] = PipxMetadata(venv_dir).injected_packages["plugin"]
    actual = Venv(venv_dir).get_venv_metadata_for_package("plugin", set())
    assert (plugin.package_version, list(actual.resources.app_paths_of_dependencies)) == ("1.0", ["helper"])


@pytest.mark.parametrize("backend", ["pip", "uv"])
@pytest.mark.parametrize(
    ("spec", "origins"), [pytest.param("{wheel}", ["{url}"], id="wheel"), pytest.param("zplugin", [], id="index")]
)
def test_earlier_snapshot_injection_uses_the_later_injections_source(
    tmp_path: Path, make_snapshot: Callable[[list[list[str]]], Path], backend: str, spec: str, origins: list[str]
) -> None:
    first_index = tmp_path / "first"
    second_index = tmp_path / "second"
    initial = write_wheel(first_index, "zplugin", "1.0")
    bundle = write_wheel(first_index, "bundle", "1.0", requires=("zplugin",))
    selected = write_wheel(second_index, "zplugin", "1.0", requires=("helper",))
    write_wheel(second_index, "helper", "1.0")
    snapshot = make_snapshot([
        ["install", "--backend", backend, str(write_wheel(tmp_path, "tool", "1.0"))],
        ["inject", "tool", str(bundle), f"--pip-args=--no-index --find-links='{first_index}'"],
        [
            "inject",
            "--force",
            "tool",
            spec.format(wheel=selected),
            f"--pip-args=--no-index --find-links='{second_index}'",
        ],
    ])
    initial.unlink()

    assert not run_pipx_cli(["install-all", str(snapshot)])
    assert not run_pipx_cli(["reinstall", "tool"])

    venv = Venv(CTX.venvs / "tool")
    assert [
        json.loads(path.read_text(encoding="utf-8"))["url"]
        for directory in venv.distribution_records(["zplugin"])
        for path in directory.glob("direct_url.json")
    ] == [url.format(url=selected.as_uri()) for url in origins]
    assert set(venv.get_venv_metadata_for_package("bundle", set()).resources.app_paths_of_dependencies) == {
        "helper",
        "zplugin",
    }


@pytest.mark.parametrize("backend", ["pip", "uv"])
def test_snapshot_preinstall_uses_the_injected_packages_source(
    tmp_path: Path, make_snapshot: Callable[[list[list[str]]], Path], backend: str, package_cache_dir: Path
) -> None:
    app_index, plugins = tmp_path / "tool", tmp_path / "plugin"
    initial = write_wheel(app_index, "plugin", "1.0")
    write_wheel(app_index, "bootstrap", "1.0", requires=("plugin",))
    app = write_wheel(app_index, "tool", "1.0", requires=("bootstrap",))
    write_wheel(plugins, "plugin", "1.0", requires=("helper",))
    write_wheel(plugins, "helper", "1.0")
    for wheel in package_cache_dir.glob("pip-*.whl"):
        shutil.copy(wheel, app_index)
    snapshot = make_snapshot([
        [
            "install",
            "--backend",
            backend,
            str(app),
            "--preinstall",
            "bootstrap",
            f"--pip-args=--no-index --find-links='{app_index}'",
        ],
        ["inject", "--force", "tool", "plugin", f"--pip-args=--no-index --find-links='{plugins}'"],
    ])
    initial.unlink()

    assert not run_pipx_cli(["install-all", str(snapshot)])

    venv = Venv(CTX.venvs / "tool")
    assert set(venv.get_venv_metadata_for_package("bootstrap", set()).resources.app_paths_of_dependencies) == {
        "helper",
        "plugin",
    }


@pytest.mark.parametrize("backend", ["pip", "uv"])
def test_snapshot_prefers_a_compatible_recorded_injection_release(
    tmp_path: Path, make_snapshot: Callable[[list[list[str]]], Path], backend: str
) -> None:
    app_index, plugins = tmp_path / "application", tmp_path / "plugins"
    initial = write_wheel(app_index, "plugin", "1.0")
    app = write_wheel(app_index, "tool", "1.0", requires=("plugin<2",))
    write_wheel(plugins, "plugin", "1.0")
    snapshot = make_snapshot([
        ["install", "--backend", backend, str(app), f"--pip-args=--find-links='{app_index}'"],
        ["inject", "--force", "tool", "plugin>=1", f"--pip-args=--no-index --find-links='{plugins}'"],
    ])
    write_wheel(plugins, "plugin", "2.0")
    initial.unlink()

    assert not run_pipx_cli(["install-all", str(snapshot)])
    assert not run_pipx_cli(["reinstall", "tool"])

    record = PipxMetadata(CTX.venvs / "tool").injected_packages["plugin"]
    assert (record.package_or_url, record.package_version, record.pinned) == ("plugin>=1", "1.0", False)


@pytest.mark.parametrize("backend", ["pip", "uv"])
@pytest.mark.parametrize("form", ["path", "reference", "name"])
def test_snapshot_injection_uses_the_preinstalled_wheel(
    tmp_path: Path, make_snapshot: Callable[[list[list[str]]], Path], backend: str, form: str, package_cache_dir: Path
) -> None:
    app_index = tmp_path / "app"
    source = {"path": tmp_path / "private", "reference": tmp_path / "private", "name": app_index}[form]
    bootstrap = write_wheel(source, "bootstrap", "1", requires=("sidecar",))
    write_wheel(app_index, "sidecar", "2")
    for wheel in package_cache_dir.glob("pip-*.whl"):
        shutil.copy(wheel, app_index)
    spec = {"path": str(bootstrap), "reference": f"bootstrap @ {bootstrap.as_uri()}", "name": "bootstrap>=1"}[form]
    snapshot = make_snapshot([
        [
            "install",
            "--backend",
            backend,
            str(write_wheel(app_index, "tool", "1")),
            "--preinstall",
            spec,
            f"--pip-args=--no-index --find-links='{app_index}'",
        ],
        ["inject", "tool", str(write_wheel(tmp_path, "plugin", "1", requires=("bootstrap",))), "--pip-args=--no-index"],
    ])

    assert not run_pipx_cli(["install-all", str(snapshot)])

    venv = Venv(CTX.venvs / "tool")
    assert set(venv.get_venv_metadata_for_package("plugin", set()).resources.app_paths_of_dependencies) == {
        "bootstrap",
        "sidecar",
    }


def test_snapshot_keeps_a_source_distribution_preinstall(
    tmp_path: Path, pipx_local_pypiserver: str, make_snapshot: Callable[[list[list[str]]], Path]
) -> None:
    source = f"{pipx_local_pypiserver.removesuffix('simple/')}packages/shell-functools-0.3.0.tar.gz"
    snapshot = make_snapshot([
        ["install", str(write_wheel(tmp_path, "tool", "1.0")), "--preinstall", source],
        ["inject", "tool", str(write_wheel(tmp_path, "plugin", "1.0"))],
    ])

    assert not run_pipx_cli(["install-all", str(snapshot)])

    venv = Venv(CTX.venvs / "tool")
    assert (venv.has_package("shell-functools"), venv.pipx_metadata.main_package.preinstall_packages) == (
        True,
        [source],
    )


@pytest.mark.parametrize(
    ("filename", "error"),
    [
        pytest.param("{wheel}", "Conflicting preinstall and replay sources for plugin", id="conflict"),
        pytest.param("malformed.whl", "Invalid wheel filename", id="invalid-wheel"),
    ],
)
def test_snapshot_refuses_an_invalid_preinstall_wheel_before_installing(
    tmp_path: Path,
    make_snapshot: Callable[[list[list[str]]], Path],
    capsys: pytest.CaptureFixture[str],
    filename: str,
    error: str,
) -> None:
    snapshot = make_snapshot([
        ["install", str(write_wheel(tmp_path, "tool", "1.0"))],
        ["inject", "tool", str(write_wheel(tmp_path, "plugin", "1.0"))],
    ])
    preinstall = write_wheel(tmp_path / "bootstrap", "plugin", "2.0")
    wheel = preinstall.rename(preinstall.with_name(filename.format(wheel=preinstall.name)))
    recorded = json.loads(snapshot.read_text(encoding="utf-8"))
    recorded["venvs"]["tool"]["metadata"]["main_package"]["preinstall_packages"] = [str(wheel)]
    snapshot.write_text(json.dumps(recorded), encoding="utf-8")

    assert run_pipx_cli(["install-all", str(snapshot)])

    assert (error in " ".join(capsys.readouterr().err.split()), (CTX.venvs / "tool").exists()) == (True, False)


def test_snapshot_restores_nothing_when_unpinned_dependencies_conflict(
    tmp_path: Path, make_snapshot: Callable[[list[list[str]]], Path], capsys: pytest.CaptureFixture[str]
) -> None:
    write_wheel(tmp_path, "helper", "1.0")
    write_wheel(tmp_path, "helper", "2.0")
    app: Final[Path] = write_wheel(tmp_path, "tool", "1.0", requires=("helper>=1",))
    plugin: Final[Path] = write_wheel(tmp_path, "plugin", "1.0", requires=("helper==2",))
    pip_args: Final[str] = f"--pip-args=--find-links='{tmp_path}'"
    snapshot: Final[Path] = make_snapshot([
        ["install", "--backend", "pip", str(app), pip_args],
        ["inject", "tool", str(plugin), pip_args],
    ])
    write_wheel(tmp_path, "tool", "1.0", requires=("helper==1",))

    assert run_pipx_cli(["install-all", str(snapshot)])

    assert ("it requires helper==1" in capsys.readouterr().err, (CTX.venvs / "tool").exists()) == (True, False)


@pytest.mark.parametrize(
    ("old_versions", "flags"),
    [pytest.param([], [], id="new"), pytest.param(["0.9"], ["--force"], id="replace")],
)
def test_snapshot_finishes_interrupted_publication(
    tmp_path: Path,
    snapshot_with_injection: Path,
    monkeypatch: pytest.MonkeyPatch,
    old_versions: list[str],
    flags: list[str],
) -> None:
    assert not any(run_pipx_cli(["install", str(write_wheel(tmp_path, "tool", version))]) for version in old_versions)
    expose = common.expose_package_resources

    def interrupt(package: PackageInfo, local_bin_dir: Path, local_man_dir: Path, *, force: bool) -> list[Path]:
        if package.package == "plugin":
            msg = "Cannot publish plugin."
            raise PipxError(msg)
        return expose(package, local_bin_dir, local_man_dir, force=force)

    with monkeypatch.context() as patch:
        patch.setattr(common, "expose_package_resources", interrupt)
        assert run_pipx_cli(["install-all", *flags, str(snapshot_with_injection)])
    assert (CTX.bin_dir / app_name("tool")).is_file()
    assert not (CTX.bin_dir / app_name("plugin")).exists()

    assert not run_pipx_cli(["install-all", str(snapshot_with_injection)])

    assert (
        PipxMetadata(CTX.venvs / "tool").main_package.package_version,
        (CTX.bin_dir / app_name("plugin")).is_file(),
    ) == (
        "1.0",
        True,
    )


@pytest.mark.parametrize(
    ("old_versions", "flags", "expected"),
    [
        pytest.param([], [], ("1.0", True), id="new"),
        pytest.param(["0.9"], ["--force"], ("0.9", False), id="replace"),
    ],
)
def test_snapshot_recovers_before_injections_finish(
    tmp_path: Path,
    snapshot_with_injection: Path,
    old_versions: list[str],
    flags: list[str],
    expected: tuple[str, bool],
) -> None:
    assert not any(run_pipx_cli(["install", str(write_wheel(tmp_path, "tool", version))]) for version in old_versions)
    stopped = subprocess.run(
        [
            sys.executable,
            "-c",
            (
                "import os\nfrom pipx.commands import install\nfrom pipx.main import cli\n"
                "install.inject_dep = lambda *args, **kwargs: os._exit(73)\ncli()"
            ),
            "install-all",
            *flags,
            str(snapshot_with_injection),
        ],
        env=pipx_subprocess_env(),
        check=False,
    )

    assert stopped.returncode == 73
    assert not run_pipx_cli(["install-all", str(snapshot_with_injection)])

    record: Final[PipxMetadata] = PipxMetadata(CTX.venvs / "tool")
    assert (record.main_package.package_version, "plugin" in record.injected_packages) == expected


@pytest.fixture
def snapshot_with_injection(tmp_path: Path, make_snapshot: Callable[[list[list[str]]], Path]) -> Path:
    return make_snapshot([
        ["install", "--backend", "pip", str(write_wheel(tmp_path, "tool", "1.0"))],
        ["inject", "--include-apps", "tool", str(write_wheel(tmp_path, "plugin", "1.0"))],
    ])


def test_install_all_rejects_an_injection_without_a_package_spec(
    snapshot_with_injection: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    snapshot = json.loads(snapshot_with_injection.read_text(encoding="utf-8"))
    snapshot["venvs"]["tool"]["metadata"]["injected_packages"]["plugin"]["package_or_url"] = None
    snapshot_with_injection.write_text(json.dumps(snapshot), encoding="utf-8")

    assert run_pipx_cli(["install-all", str(snapshot_with_injection)]) == 1

    assert ("A package spec is not available for plugin" in capsys.readouterr().err, (CTX.venvs / "tool").exists()) == (
        True,
        False,
    )


def test_install_all_keeps_a_file_at_the_environment_path(
    snapshot_with_injection: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    entry = CTX.venvs / "tool"
    entry.write_text("keep me", encoding="utf-8")

    assert run_pipx_cli(["install-all", str(snapshot_with_injection)]) == 1

    message = f"Cannot install tool: {entry} is not a directory. Move or remove it and try again."
    assert pipx_wrap(message, stream=sys.stderr) in capsys.readouterr().err
    assert entry.read_text(encoding="utf-8") == "keep me"


def test_install_all_keeps_a_broken_link_at_the_environment_path(
    snapshot_with_injection: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    entry = CTX.venvs / "tool"
    entry.symlink_to("gone", target_is_directory=True)

    assert run_pipx_cli(["install-all", "--force", str(snapshot_with_injection)]) == 1

    message = f"Cannot install tool: {entry} is not a directory. Move or remove it and try again."
    assert pipx_wrap(message, stream=sys.stderr) in capsys.readouterr().err
    assert entry.readlink() == Path("gone")
    assert not entry.exists()


def test_install_all_can_retry_after_a_pinned_injection_fails(
    tmp_path: Path, make_snapshot: Callable[[list[list[str]]], Path]
) -> None:
    wheel: Final[Path] = write_wheel(tmp_path, "plugin", "1.0")
    app: Final[Path] = write_wheel(tmp_path, "mytool", "1.0")
    snapshot: Final[Path] = make_snapshot([
        ["install", "--backend", "pip", str(app)],
        ["inject", "mytool", "plugin>=1", f'--pip-args=--no-index --find-links="{tmp_path}"'],
        ["pin", "mytool", "--injected-only"],
    ])
    wheel.unlink()

    assert run_pipx_cli(["install-all", str(snapshot)])
    assert not (CTX.venvs / "mytool").exists()

    write_wheel(tmp_path, "plugin", "1.0")
    assert not run_pipx_cli(["install-all", str(snapshot)])

    assert PipxMetadata(CTX.venvs / "mytool").injected_packages["plugin"].pinned


def test_install_all_refuses_a_direct_injection_with_a_different_version(
    tmp_path: Path, make_snapshot: Callable[[list[list[str]]], Path], capsys: pytest.CaptureFixture[str]
) -> None:
    plugin: Final[Path] = write_wheel(tmp_path, "plugin", "1.0")
    app: Final[Path] = write_wheel(tmp_path, "mytool", "1.0")
    snapshot: Final[Path] = make_snapshot([
        ["install", "--backend", "pip", str(app)],
        ["inject", "mytool", str(plugin)],
        ["pin", "mytool", "--injected-only"],
    ])
    recorded = json.loads(snapshot.read_text(encoding="utf-8"))
    recorded["venvs"]["mytool"]["metadata"]["injected_packages"]["plugin"]["package_version"] = "2.0"
    snapshot.write_text(json.dumps(recorded), encoding="utf-8")

    assert run_pipx_cli(["install-all", str(snapshot)])

    assert (
        "requires 2.0" in capsys.readouterr().err,
        (CTX.venvs / "mytool").exists(),
    ) == (True, False)


@pytest.mark.parametrize(
    ("flag", "recorded_args"),
    [
        pytest.param("--project", ["--project", "settings"], id="project-directory"),
        pytest.param("--config-file", ["--config-file=settings.toml"], id="config-file"),
    ],
)
def test_snapshot_rejects_relative_uv_configuration_of_injected_packages(
    make_snapshot: Callable[[list[list[str]]], Path],
    capsys: pytest.CaptureFixture[str],
    flag: str,
    recorded_args: list[str],
) -> None:
    snapshot: Final[Path] = make_snapshot([
        ["install", "--backend", "pip", "pycowsay"],
        ["inject", "pycowsay", PKG["black"]["spec"]],
    ])
    contents = json.loads(snapshot.read_text(encoding="utf-8"))
    metadata = contents["venvs"]["pycowsay"]["metadata"]
    metadata["backend"] = "uv"
    metadata["injected_packages"]["black"]["pip_args"] = recorded_args
    snapshot.write_text(json.dumps(contents), encoding="utf-8")
    capsys.readouterr()

    assert run_pipx_cli(["install-all", str(snapshot)])

    assert (
        f"Use an absolute path for {flag} in the snapshot" in " ".join(capsys.readouterr().err.split()),
        (CTX.venvs / "pycowsay").exists(),
    ) == (True, False)


@pytest.mark.parametrize(
    ("install_all_args", "expected_cooldown"),
    [
        pytest.param([], 7, id="stored"),
        pytest.param(["--cooldown", "0"], 0, id="override"),
    ],
)
def test_install_all(
    *,
    package_cache_dir: Path,
    capsys: pytest.CaptureFixture[str],
    make_pylock: Callable[[str, str], Path],
    make_snapshot: Callable[[list[list[str]]], Path],
    install_all_args: list[str],
    expected_cooldown: int,
) -> None:
    pip_args: Final[str] = f"--pip-args=--no-index --find-links={package_cache_dir}"
    lock_file: Final[Path] = make_pylock("pycowsay", "0.0.0.2")
    spec_file: Final[Path] = make_snapshot([
        ["install", "--cooldown", "7", pip_args, "pycowsay"],
        ["install", "--force", "--app", "pycowsay", "--lock", str(lock_file), "pycowsay"],
        ["install", "--cooldown", "7", pip_args, PKG["black"]["spec"]],
        ["inject", "black", pip_args, "pycowsay"],
    ])

    assert not run_pipx_cli(["install-all", *install_all_args, pip_args, str(spec_file)])
    capsys.readouterr()
    assert not run_pipx_cli(["list", "--json"])

    installed_names: Final[list[str]] = sorted(json.loads(capsys.readouterr().out)["venvs"])
    black_metadata: Final[PipxMetadata] = PipxMetadata(CTX.venvs / "black")
    pycowsay_metadata: Final[PipxMetadata] = PipxMetadata(CTX.venvs / "pycowsay")
    assert (
        installed_names,
        sorted(black_metadata.injected_packages),
        pycowsay_metadata.main_package.expected_apps,
        pycowsay_metadata.main_package.lock_file,
        pycowsay_metadata.main_package.cooldown_days,
        black_metadata.main_package.cooldown_days,
        black_metadata.injected_packages["pycowsay"].cooldown_days,
    ) == (
        ["black", "pycowsay"],
        ["pycowsay"],
        ["pycowsay"],
        lock_file.resolve(),
        7,
        expected_cooldown,
        expected_cooldown,
    )


@pytest.fixture
def make_snapshot(
    pipx_temp_env: None,  # ruff:ignore[unused-function-parameter]  # the temp env must be active while installing
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> Callable[[list[list[str]]], Path]:
    def create(commands: list[list[str]]) -> Path:
        for command in commands:
            assert not run_pipx_cli(command)
        capsys.readouterr()
        assert not run_pipx_cli(["list", "--json"])
        (spec_file := tmp_path / "pipx.json").write_text(capsys.readouterr().out, encoding="utf-8")
        assert not run_pipx_cli(["uninstall-all"])
        capsys.readouterr()
        return spec_file

    return create


@pytest.mark.parametrize(
    ("pin_args", "expected_pins"),
    [
        pytest.param([], (True, True), id="all"),
        pytest.param(["--injected-only"], (False, True), id="injected-only"),
    ],
)
def test_install_all_restores_pins(
    make_snapshot: Callable[[list[list[str]]], Path], pin_args: list[str], expected_pins: tuple[bool, bool]
) -> None:
    spec_file: Final[Path] = make_snapshot([
        ["install", "pycowsay"],
        ["inject", "pycowsay", PKG["black"]["spec"]],
        ["pin", "pycowsay", *pin_args],
    ])

    assert not run_pipx_cli(["install-all", str(spec_file)])

    metadata: Final[PipxMetadata] = PipxMetadata(CTX.venvs / "pycowsay")
    assert (metadata.main_package.pinned, metadata.injected_packages["black"].pinned) == expected_pins


@pytest.mark.parametrize(
    ("python_arg", "source"),
    [
        pytest.param([], "recorded", id="recorded"),
        pytest.param(["--python", sys.executable], "explicit", id="explicit"),
    ],
)
def test_install_all_selects_interpreter(
    recorded_snapshot: tuple[Path, Path],
    mocker: MockerFixture,
    python_arg: list[str],
    source: str,
) -> None:
    spec_file, recorded = recorded_snapshot
    install: Final[MockType] = mocker.patch("pipx.commands.install.install", autospec=True)
    assert not run_pipx_cli(["install-all", str(spec_file), *python_arg])
    expected: Final[dict[str, Path]] = {"recorded": recorded, "explicit": Path(sys.executable).resolve()}
    assert Path(install.call_args.args[3].environment.python).resolve() == expected[source]


@pytest.fixture
def recorded_snapshot(record_interpreter: Callable[[Path], Path], tmp_path: Path) -> tuple[Path, Path]:
    (recorded := tmp_path / "python-recorded").touch()
    return record_interpreter(recorded), recorded


@pytest.fixture
def record_interpreter(make_snapshot: Callable[[list[list[str]]], Path]) -> Callable[[Path], Path]:
    spec_file: Final[Path] = make_snapshot([["install", "pycowsay"]])

    def record(recorded: Path) -> Path:
        snapshot = json.loads(spec_file.read_text(encoding="utf-8"))
        snapshot["venvs"]["pycowsay"]["metadata"]["source_interpreter"] = {
            "__type__": "Path",
            "__Path__": str(recorded),
        }
        spec_file.write_text(json.dumps(snapshot), encoding="utf-8")
        return spec_file

    return record


def test_install_all_reports_missing_recorded_interpreter(
    recorded_snapshot: tuple[Path, Path], capsys: pytest.CaptureFixture[str]
) -> None:
    spec_file, recorded = recorded_snapshot
    recorded.unlink()
    assert not run_pipx_cli(["install-all", str(spec_file)])
    printed: Final[str] = " ".join(capsys.readouterr().out.split())
    assert ("The exported python interpreter" in printed, "is ignored as not found" in printed) == (True, True)


@pytest.fixture(params=[pytest.param(True, id="other-python"), pytest.param(False, id="missing")])
def recorded_snapshot_for_force(
    recorded_snapshot: tuple[Path, Path], request: pytest.FixtureRequest
) -> tuple[Path, Path]:
    spec_file, recorded = recorded_snapshot
    if not request.param:
        recorded.unlink()
    return spec_file, recorded


def test_install_all_force_selects_the_target_interpreter(
    recorded_snapshot_for_force: tuple[Path, Path], mocker: MockerFixture
) -> None:
    spec_file, recorded = recorded_snapshot_for_force
    assert not run_pipx_cli(["install", "pycowsay"])
    original: Final[Path | None] = PipxMetadata(CTX.venvs / "pycowsay").source_interpreter
    assert original is not None
    assert original != recorded
    install: Final[MockType] = mocker.patch("pipx.commands.install.install", autospec=True)

    assert not run_pipx_cli(["install-all", "--force", str(spec_file)])

    assert Path(install.call_args.args[3].environment.python).resolve() == original.resolve()


def test_install_all_refuses_to_replace_an_incompatible_recorded_interpreter(
    make_snapshot: Callable[[list[list[str]]], Path],
    root: Path,
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
    mocker: MockerFixture,
) -> None:
    project: Final[Path] = tmp_path / "recorded-project"
    shutil.copytree(root / "testdata/empty_project", project)
    spec_file: Final[Path] = make_snapshot([["install", "--backend", "pip", str(project)]])
    pyproject: Final[Path] = project / "pyproject.toml"
    pyproject.write_text(
        pyproject.read_text(encoding="utf-8").replace('requires-python = ">=3.10"', 'requires-python = ">=99"'),
        encoding="utf-8",
    )
    # Homebrew's interpreter can sit in a group-writable Cellar on the CI runner.
    mocker.patch("pipx.commands.install._distrusted_interpreter", autospec=True, return_value=None)
    fallback: Final[MockType] = mocker.patch("pipx.commands.install.interpreter_for", autospec=True)

    assert run_pipx_cli(["install-all", str(spec_file)]) == 1

    assert "The snapshot could not be restored with a Python that satisfies '>=99'." in " ".join(
        capsys.readouterr().err.split()
    )
    assert (fallback.call_count, (CTX.bin_dir / app_name("empty-project")).exists()) == (0, False)


@pytest.mark.skipif(shutil.which("uv") is None, reason="needs uv")
def test_install_all_force_keeps_the_existing_environment_when_python_is_incompatible(
    make_snapshot: Callable[[list[list[str]]], Path],
    root: Path,
    tmp_path: Path,
    mocker: MockerFixture,
) -> None:
    project: Final[Path] = tmp_path / "recorded-project"
    shutil.copytree(root / "testdata/empty_project", project)
    install: Final[list[str]] = ["install", "--backend", "uv", str(project)]
    spec_file: Final[Path] = make_snapshot([install])
    assert not run_pipx_cli(install)
    venv_dir: Final[Path] = CTX.venvs / "empty-project"
    original: Final[PackageInfo] = PipxMetadata(venv_dir).main_package
    pyproject: Final[Path] = project / "pyproject.toml"
    python_version: Final[str] = f"{sys.version_info.major}.{sys.version_info.minor}"
    pyproject.write_text(
        pyproject
        .read_text(encoding="utf-8")
        .replace('version = "0.1.0"', 'version = "0.2.0"')
        .replace('requires-python = ">=3.10"', f'requires-python = "<{python_version}"'),
        encoding="utf-8",
    )
    fallback: Final[MockType] = mocker.patch(
        "pipx.commands.install.interpreter_for", autospec=True, side_effect=PipxError("No compatible interpreter")
    )

    assert run_pipx_cli(["install-all", "--force", str(spec_file)]) == 1

    assert (fallback.call_count, PipxMetadata(venv_dir).main_package) == (1, original)
    assert (CTX.bin_dir / app_name("empty-project")).is_file()


def _inside_venv(tmp_path: Path) -> Path:
    (bootstrap := tmp_path / "bootstrap" / "bin").mkdir(parents=True)
    (bootstrap.parent / "pyvenv.cfg").touch()
    (python := bootstrap / "python3").touch()
    return python


def _in_shared_directory(tmp_path: Path, *, mode: int = 0o777) -> Path:
    (shared := tmp_path / "shared").mkdir()
    shared.chmod(mode)
    (python := shared / "python3").touch()
    return python


def _linked_into_shared_directory(tmp_path: Path) -> Path:
    (link := tmp_path / "python3").symlink_to(_in_shared_directory(tmp_path))
    return link


@pytest.mark.parametrize(
    ("place", "reason"),
    [
        pytest.param(_inside_venv, "it is inside a virtual environment", id="inside-venv"),
        pytest.param(_in_shared_directory, "another account can change", id="shared-directory", marks=SKIP_IF_WINDOWS),
        pytest.param(
            partial(_in_shared_directory, mode=0o775),
            "another account can change",
            id="group-writable-directory",
            marks=SKIP_IF_WINDOWS,
        ),
        pytest.param(
            _linked_into_shared_directory,
            "another account can change",
            id="linked-into-shared-directory",
            marks=SKIP_IF_WINDOWS,
        ),
    ],
)
def test_install_all_replaces_distrusted_recorded_interpreter_with_default(
    *,
    record_interpreter: Callable[[Path], Path],
    tmp_path: Path,
    mocker: MockerFixture,
    capsys: pytest.CaptureFixture[str],
    place: Callable[[Path], Path],
    reason: str,
) -> None:
    install: Final[MockType] = mocker.patch("pipx.commands.install.install", autospec=True)

    assert not run_pipx_cli(["install-all", str(record_interpreter(place(tmp_path)))])

    assert (
        Path(install.call_args.args[3].environment.python).resolve(),
        f"is ignored as {reason}" in " ".join(capsys.readouterr().out.split()),
    ) == (Path(sys.executable).resolve(), True)


@pytest.mark.usefixtures("pipx_temp_env")
def test_install_all_force_ignores_explicit_python(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    assert not run_pipx_cli(["install", "pycowsay"])
    capsys.readouterr()
    assert not run_pipx_cli(["list", "--json"])
    (spec_file := tmp_path / "pipx.json").write_text(capsys.readouterr().out, encoding="utf-8")

    assert not run_pipx_cli(["install-all", str(spec_file), "--force", "--python", sys.executable])
    assert "pipx ignores --python when you pass --force" in capsys.readouterr().out


@pytest.mark.usefixtures("pipx_temp_env")
def test_install_all_multiple_errors(root: Path, capsys: pytest.CaptureFixture[str]) -> None:
    pipx_metadata_path: Final[Path] = root / "testdata" / "pipx_metadata_multiple_errors.json"
    assert run_pipx_cli(["install-all", str(pipx_metadata_path)])
    captured = capsys.readouterr()
    log_file: Final[Path] = current_log_file()
    pip_errors: Final[str] = log_file.with_name(f"{log_file.stem}_pip_errors.log").read_text(encoding="utf-8")
    assert (
        "The following package(s) failed to install: dotenv, weblate" in captured.err,
        f"No packages installed after running 'pipx install-all {pipx_metadata_path}'" in captured.out,
        "dotenv" in pip_errors,
        "weblate" in pip_errors,
    ) == (True, True, True, True)


def test_install_all_reports_injected_failure(
    tmp_path: Path, capsys: pytest.CaptureFixture[str], make_snapshot: Callable[[list[list[str]]], Path]
) -> None:
    spec_file: Final[Path] = make_snapshot([["install", "black"], ["inject", "black", "pycowsay"]])
    missing_spec: Final[str] = (tmp_path / "missing").as_posix()
    spec_file.write_text(
        spec_file.read_text(encoding="utf-8").replace(
            '"package_or_url": "pycowsay"', f'"package_or_url": "{missing_spec}"'
        ),
        encoding="utf-8",
    )

    result: Final[int] = run_pipx_cli(["install-all", str(spec_file)])

    error: Final[str] = " ".join(capsys.readouterr().err.split())
    expected_error: Final[str] = " ".join(pipx_wrap(f"{missing_spec} does not exist", stream=sys.stderr).split())
    assert (result, expected_error in error) == (1, True)


@pytest.mark.parametrize(
    ("install_all_args", "expected_pip_args"),
    [
        pytest.param([], ["--no-cache-dir"], id="recorded"),
        pytest.param(["--pip-args=--no-compile"], ["--no-compile"], id="override"),
    ],
)
def test_install_all_restores_recorded_args(
    make_snapshot: Callable[[list[list[str]]], Path], install_all_args: list[str], expected_pip_args: list[str]
) -> None:
    spec_file: Final[Path] = make_snapshot([
        ["install", "--system-site-packages", "--pip-args=--no-cache-dir", "black"],
        ["inject", "black", "--pip-args=--no-cache-dir", "pycowsay"],
    ])

    assert not run_pipx_cli(["install-all", *install_all_args, str(spec_file)])

    metadata: Final[PipxMetadata] = PipxMetadata(CTX.venvs / "black")
    assert (
        metadata.venv_args,
        metadata.main_package.pip_args,
        metadata.injected_packages["pycowsay"].pip_args,
    ) == (["--system-site-packages"], expected_pip_args, expected_pip_args)


def test_install_all_pip_args_keep_recorded_index(
    make_snapshot: Callable[[list[list[str]]], Path], package_cache_dir: Path
) -> None:
    index_args: Final[list[str]] = ["--no-index", f"--find-links={package_cache_dir}"]
    spec_file: Final[Path] = make_snapshot([
        ["install", f"--pip-args={' '.join(index_args)} --no-cache-dir", "pycowsay"],
    ])

    assert not run_pipx_cli(["install-all", "--pip-args=--no-compile", str(spec_file)])

    assert PipxMetadata(CTX.venvs / "pycowsay").main_package.pip_args == [*index_args, "--no-compile"]


def test_install_all_leaves_directory_named_in_recorded_venv_args(
    tmp_path: Path, make_snapshot: Callable[[list[list[str]]], Path]
) -> None:
    spec_file: Final[Path] = make_snapshot([["install", "--backend", "pip", "pycowsay"]])
    spec = json.loads(spec_file.read_text(encoding="utf-8"))
    (other_dir := tmp_path / "documents").mkdir()
    (other_dir / "notes.txt").write_text("keep", encoding="utf-8")
    spec["venvs"]["pycowsay"]["metadata"]["venv_args"] = ["--clear", str(other_dir)]
    spec_file.write_text(json.dumps(spec), encoding="utf-8")

    assert not run_pipx_cli(["install-all", str(spec_file)])

    assert sorted(path.name for path in other_dir.iterdir()) == ["notes.txt"]


@pytest.mark.skipif(shutil.which("uv") is None, reason="uv binary not on PATH")
def test_install_all_drops_recorded_pip_args_for_another_backend(
    make_snapshot: Callable[[list[list[str]]], Path],
) -> None:
    spec_file: Final[Path] = make_snapshot([
        ["install", "--backend", "pip", "--pip-args=--progress-bar off", "pycowsay"],
        ["inject", "pycowsay", "--pip-args=--progress-bar off", PKG["black"]["spec"]],
    ])

    assert not run_pipx_cli(["install-all", "--backend", "uv", str(spec_file)])

    metadata: Final[PipxMetadata] = PipxMetadata(CTX.venvs / "pycowsay")
    assert (metadata.backend, metadata.main_package.pip_args, metadata.injected_packages["black"].pip_args) == (
        "uv",
        [],
        [],
    )


@pytest.mark.skipif(shutil.which("uv") is None, reason="uv binary not on PATH")
def test_install_all_warns_about_dropped_pip_args(
    make_snapshot: Callable[[list[list[str]]], Path], caplog: pytest.LogCaptureFixture
) -> None:
    spec_file: Final[Path] = make_snapshot([
        ["install", "--backend", "pip", "--pip-args=--progress-bar off", "pycowsay"]
    ])

    assert not run_pipx_cli(["install-all", "--backend", "uv", str(spec_file)])

    assert "Ignoring pip args recorded for the pip backend of pycowsay: --progress-bar off\n" in caplog.text


@pytest.mark.skipif(shutil.which("uv") is None, reason="uv binary not on PATH")
def test_install_all_keeps_ambiguous_pip_abbreviation_as_typed(
    make_snapshot: Callable[[list[list[str]]], Path], caplog: pytest.LogCaptureFixture
) -> None:
    # pip rejects --pr, a prefix of --pre, --prefix and --progress-bar, so it must not replay as uv's --prerelease
    spec_file: Final[Path] = make_snapshot([["install", "--backend", "pip", "--pip-args=--pre", "pycowsay"]])
    spec_file.write_text(spec_file.read_text(encoding="utf-8").replace('"--pre"', '"--pr"'), encoding="utf-8")

    assert not run_pipx_cli(["install-all", "--backend", "uv", str(spec_file)])

    assert (
        "Ignoring pip args recorded for the pip backend of pycowsay: --pr\n" in caplog.text,
        PipxMetadata(CTX.venvs / "pycowsay").main_package.pip_args,
    ) == (True, [])


@pytest.mark.skipif(shutil.which("uv") is None, reason="uv binary not on PATH")
def test_install_all_warning_redacts_index_credentials(
    make_snapshot: Callable[[list[list[str]]], Path], credentialed_index_url: str, caplog: pytest.LogCaptureFixture
) -> None:
    spec_file: Final[Path] = make_snapshot([
        [
            "install",
            "--backend",
            "pip",
            f"--pip-args=--progress-bar off --index-url {credentialed_index_url}",
            "pycowsay",
        ]
    ])

    assert not run_pipx_cli(["install-all", "--backend", "uv", str(spec_file)])

    redacted: Final[str] = credentialed_index_url.replace("user:s3cret", "****:****")
    assert (
        "Ignoring pip args recorded for the pip backend of pycowsay: --progress-bar off; translated for uv: "
        f"--default-index {redacted}\n"
    ) in caplog.text


@pytest.fixture
def credentialed_index_url(pipx_temp_env: None) -> str:  # ruff:ignore[unused-function-parameter]  # it sets the index
    scheme, _, location = os.environ["PIP_INDEX_URL"].partition("://")
    return f"{scheme}://user:s3cret@{location}"


@pytest.mark.skipif(shutil.which("uv") is None, reason="uv binary not on PATH")
@pytest.mark.parametrize(
    ("recorded_backend", "recorded_args", "expected_args"),
    [
        pytest.param("pip", "--index-url {url}", "--default-index {url}", id="pip-index-url"),
        pytest.param("pip", "--index-url={url}", "--default-index {url}", id="pip-joined-value"),
        pytest.param("pip", "-i{url}", "--default-index {url}", id="pip-short-joined-value"),
        pytest.param("pip", "--index-u {url}", "--default-index {url}", id="pip-abbreviated-index-url"),
        pytest.param("pip", "--index={url}", "--default-index {url}", id="pip-index-abbreviates-index-url"),
        pytest.param(
            "pip",
            "--extra-i {url} --find-l {links} --no-ind --tr localhost",
            "--index {url} --find-links {links} --no-index --allow-insecure-host localhost",
            id="pip-abbreviated-options",
        ),
        pytest.param(
            "pip",
            "--extra-index-url {url} --find-links {links} --no-index",
            "--index {url} --find-links {links} --no-index",
            id="pip-extra-index-and-find-links",
        ),
        pytest.param(
            "pip",
            "--pre --trusted-host localhost -c {constraints} --keyring-provider disabled",
            "--prerelease allow --allow-insecure-host localhost --constraints {constraints} "
            "--keyring-provider disabled",
            id="pip-resolver-options",
        ),
        pytest.param("uv", "--default-index {url}", "--index-url {url}", id="uv-default-index"),
        pytest.param(
            "uv", "--allow-insecure-host= --default-index {url}", "--index-url {url}", id="uv-empty-insecure-host"
        ),
        pytest.param("uv", "--index=private={url}", "--extra-index-url {url}", id="uv-named-index"),
        pytest.param(
            "uv",
            "--no-index -f {links},{links}",
            "--no-index --find-links {links} --find-links {links}",
            id="uv-find-links-list",
        ),
        pytest.param(
            "uv",
            "--prerelease=allow --allow-insecure-host localhost --constraints {constraints}",
            "--pre --trusted-host localhost --constraint {constraints}",
            id="uv-resolver-options",
        ),
        pytest.param("uv", "--index-strategy unsafe-best-match", "", id="uv-pip-index-strategy"),
        pytest.param("uv", "--prerelease if-necessary", "", id="uv-prerelease-without-pip-equivalent"),
    ],
)
def test_install_all_translates_recorded_pip_args_for_another_backend(
    *,
    make_snapshot: Callable[[list[list[str]]], Path],
    package_cache_dir: Path,
    tmp_path: Path,
    credentialed_index_url: str,
    recorded_backend: str,
    recorded_args: str,
    expected_args: str,
) -> None:
    (constraints := tmp_path / "constraints.txt").write_text("pycowsay\n", encoding="utf-8")
    values: Final[dict[str, str]] = {
        "url": credentialed_index_url,
        "links": str(package_cache_dir),
        "constraints": str(constraints),
    }
    spec_file: Final[Path] = make_snapshot([
        ["install", "--backend", recorded_backend, f"--pip-args={recorded_args.format(**values)}", "pycowsay"]
    ])

    other_backend: Final[str] = {"pip": "uv", "uv": "pip"}[recorded_backend]
    assert not run_pipx_cli(["install-all", "--backend", other_backend, str(spec_file)])

    assert PipxMetadata(CTX.venvs / "pycowsay").main_package.pip_args == expected_args.format(**values).split()


@pytest.mark.skipif(shutil.which("uv") is None, reason="uv binary not on PATH")
@pytest.mark.parametrize(
    ("recorded_backend", "recorded_args", "untranslatable"),
    [
        pytest.param("uv", "--index-strategy first-index", "--index-strategy first-index", id="uv-index-strategy"),
        pytest.param(
            "uv",
            "--allow-insecure-host http://localhost",
            "--allow-insecure-host http://localhost",
            id="uv-insecure-host-url",
        ),
        pytest.param("pip", "--keyring-provider import", "--keyring-provider import", id="pip-keyring-provider"),
        pytest.param("pip", "--keyring-p import", "--keyring-provider import", id="pip-abbreviated-keyring-provider"),
    ],
)
def test_install_all_refuses_untranslatable_index_args(
    make_snapshot: Callable[[list[list[str]]], Path],
    capsys: pytest.CaptureFixture[str],
    recorded_backend: str,
    recorded_args: str,
    untranslatable: str,
) -> None:
    spec_file: Final[Path] = make_snapshot([
        ["install", "--backend", recorded_backend, f"--pip-args={recorded_args}", "pycowsay"]
    ])
    other_backend: Final[str] = {"pip": "uv", "uv": "pip"}[recorded_backend]

    result: Final[int] = run_pipx_cli(["install-all", "--backend", other_backend, str(spec_file)])

    expected: Final[str] = (
        f"Cannot install pycowsay with the {other_backend} backend: its recorded index option {untranslatable} has "
        f"no {other_backend} equivalent, and dropping it could install from a different index."
    )
    assert (result, expected in " ".join(capsys.readouterr().err.split()), (CTX.venvs / "pycowsay").exists()) == (
        1,
        True,
        False,
    )


@pytest.mark.skipif(shutil.which("uv") is None, reason="uv binary not on PATH")
@pytest.mark.parametrize(
    ("snapshot_backend", "recorded_args", "flags", "expected_args"),
    [
        pytest.param("pip", "--index-url {url}", ["--force", "--backend", "uv"], "--index-url {url}", id="force"),
        pytest.param("pip", "--keyring-provider import", ["--backend", "uv"], "--pre", id="skip"),
        pytest.param("uv", "--default-index {url}", ["--force"], "--index-url {url}", id="uv-snapshot"),
    ],
)
def test_install_all_uses_existing_backend_for_pip_args(
    make_snapshot: Callable[[list[list[str]]], Path],
    snapshot_backend: str,
    recorded_args: str,
    flags: list[str],
    expected_args: str,
) -> None:
    url: Final[str] = os.environ["PIP_INDEX_URL"]
    spec_file: Final[Path] = make_snapshot([
        ["install", "--backend", snapshot_backend, f"--pip-args={recorded_args.format(url=url)}", "pycowsay"]
    ])
    assert not run_pipx_cli(["install", "--backend", "pip", "--pip-args=--pre", "pycowsay"])

    assert not run_pipx_cli(["install-all", *flags, str(spec_file)])

    metadata: Final[PipxMetadata] = PipxMetadata(CTX.venvs / "pycowsay")
    assert (metadata.backend, metadata.main_package.pip_args) == ("pip", expected_args.format(url=url).split())


@pytest.mark.skipif(shutil.which("uv") is None, reason="uv binary not on PATH")
@pytest.mark.parametrize(
    ("recorded_args", "flags", "expected_args"),
    [
        pytest.param("--index-url {url}", ["--force"], "--default-index {url}", id="resolve-wheel"),
        pytest.param("--keyring-provider import", [], "", id="skip-untranslatable"),
    ],
)
def test_install_all_restores_pip_snapshot_into_uv(
    *,
    tmp_path: Path,
    make_snapshot: Callable[[list[list[str]]], Path],
    recorded_args: str,
    flags: list[str],
    expected_args: str,
    caplog: pytest.LogCaptureFixture,
) -> None:
    url: Final[str] = os.environ["PIP_INDEX_URL"]
    wheel: Final[str] = write_wheel(tmp_path, "tool", "1").as_uri()
    snapshot: Final[Path] = make_snapshot([
        ["install", "--backend", "pip", f"--pip-args={recorded_args.format(url=url)}", wheel]
    ])
    assert not run_pipx_cli(["install", "--backend", "uv", wheel])

    assert not run_pipx_cli(["install-all", "--backend", "pip", *flags, str(snapshot)])

    assert "Ignoring --backend=pip" in caplog.text
    metadata: Final[PipxMetadata] = PipxMetadata(CTX.venvs / "tool")
    assert (metadata.backend, metadata.main_package.pip_args) == ("uv", expected_args.format(url=url).split())


def test_install_all_skips_existing_environment_without_the_original_wheel(
    tmp_path: Path, make_snapshot: Callable[[list[list[str]]], Path]
) -> None:
    wheel: Final[Path] = write_wheel(tmp_path, "tool", "1")
    snapshot: Final[Path] = make_snapshot([["install", "--backend", "pip", wheel.as_uri()]])
    assert not run_pipx_cli(["install", "--backend", "pip", str(write_wheel(tmp_path, "tool", "2"))])
    wheel.rename(tmp_path / "moved.whl")

    assert not run_pipx_cli(["install-all", str(snapshot)])

    assert PipxMetadata(CTX.venvs / "tool").main_package.package_version == "2"


def test_install_all_keeps_recovered_environment_name(
    tmp_path: Path, make_snapshot: Callable[[list[list[str]]], Path]
) -> None:
    wheel: Final[str] = str(write_wheel(tmp_path, "my_tool", "1"))
    snapshot: Final[Path] = make_snapshot([["install", "--backend", "pip", wheel]])
    assert not run_pipx_cli(["install", "--backend", "pip", wheel])
    CTX.trash.mkdir(exist_ok=True)
    canonical: Final[Path] = CTX.venvs / "my-tool"
    canonical.rename(CTX.trash / "my_tool-d9fca04d-pipx-recovery")

    assert not run_pipx_cli(["install-all", str(snapshot)])

    assert (CTX.venvs / "my_tool").is_dir()
    assert not canonical.exists()


@pytest.mark.usefixtures("pipx_temp_env")
def test_install_all_rejects_missing_spec_file(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    spec_file: Final[Path] = tmp_path / "pipx.json"

    result: Final[int] = run_pipx_cli(["install-all", str(spec_file)])

    expected: Final[str] = " ".join(
        pipx_wrap(
            f"Unable to read the spec metadata file {spec_file}: No such file or directory", stream=sys.stderr
        ).split()
    )
    assert (result, expected in " ".join(capsys.readouterr().err.split())) == (1, True)


@pytest.mark.parametrize(
    ("content", "expected_error"),
    [
        pytest.param(b"\xff", "The spec metadata file {file} is not valid JSON.", id="binary"),
        pytest.param(b"{", "The spec metadata file {file} is not valid JSON.", id="truncated"),
        pytest.param(b"[]", "The spec metadata file {file} is invalid.", id="not-an-object"),
        pytest.param(b'{"venvs": []}', "The spec metadata file {file} is invalid.", id="venvs-not-an-object"),
        pytest.param(b'{"venvs": {}}', "No packages found in the spec metadata file {file}.", id="no-venvs"),
        pytest.param(
            b'{"venvs": {"x": {}}}',
            "Entry 'x' in the spec metadata file {file} is missing 'metadata'.",
            id="no-metadata",
        ),
        pytest.param(
            b'{"venvs": {"x": {"metadata": {"pipx_metadata_version": "0.12"}}}}',
            "Entry 'x' in the spec metadata file {file} is missing 'main_package'.",
            id="no-main-package",
        ),
        pytest.param(
            b'{"venvs": {"x": {"metadata": "x"}}}',
            "Entry 'x' in the spec metadata file {file} is malformed: string indices must be integers, not 'str'",
            id="metadata-not-an-object",
        ),
    ],
)
@pytest.mark.usefixtures("pipx_temp_env")
def test_install_all_rejects_bad_spec_file(
    tmp_path: Path, capsys: pytest.CaptureFixture[str], content: bytes, expected_error: str
) -> None:
    (spec_file := tmp_path / "pipx.json").write_bytes(content)

    result: Final[int] = run_pipx_cli(["install-all", str(spec_file)])

    error: Final[str] = " ".join(capsys.readouterr().err.split())
    expected: Final[str] = " ".join(pipx_wrap(expected_error.format(file=spec_file), stream=sys.stderr).split())
    assert (result, expected in error) == (1, True)


_TEST_INSTALL_ALL_PRINTS_PROGRESS_IN_SPEC_ORDER_PATTERN: Final[re.Pattern[str]] = re.compile(
    r"^installing ([\w-]+)", re.MULTILINE
)


def test_install_all_prints_progress_in_spec_order(
    capsys: pytest.CaptureFixture[str],
    before_venv_subprocess: Callable[[Path, Callable[[], None]], None],
    spec_file: Path,
) -> None:
    venv_names: Final[list[str]] = list(json.loads(spec_file.read_text(encoding="utf-8"))["venvs"])
    hold_first_venv_until_others_start(before_venv_subprocess, venv_names)

    assert not run_pipx_cli(["install-all", str(spec_file)])

    assert _TEST_INSTALL_ALL_PRINTS_PROGRESS_IN_SPEC_ORDER_PATTERN.findall(capsys.readouterr().err) == venv_names


@pytest.fixture
def spec_file(make_snapshot: Callable[[list[list[str]]], Path]) -> Path:
    return make_snapshot([["install", spec] for spec in ("pycowsay", PKG["pbr"]["spec"], PKG["black"]["spec"])])


def test_install_all_refuses_an_environment_name_outside_the_store(spec_file: Path, tmp_path: Path) -> None:
    spec = json.loads(spec_file.read_text(encoding="utf-8"))
    spec["venvs"] = {"pycowsay": spec["venvs"]["pycowsay"]}
    spec["venvs"]["pycowsay"]["metadata"]["main_package"]["package"] = str(tmp_path / "outside")
    spec_file.write_text(json.dumps(spec), encoding="utf-8")
    # pipx canonicalizes the name before it becomes a directory
    outside: Final[Path] = Path(canonicalize_name(str(tmp_path / "outside")))

    assert (run_pipx_cli(["install-all", str(spec_file)]), outside.exists()) == (1, False)


@pytest.mark.usefixtures("pipx_temp_env")
def test_install_all_leaves_injected_packages_of_a_skipped_environment(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    assert not run_pipx_cli(["install", "pycowsay"])
    assert not run_pipx_cli(["inject", "pycowsay", PKG["pbr"]["spec"]])
    capsys.readouterr()
    assert not run_pipx_cli(["list", "--json"])
    (spec_file := tmp_path / "pipx.json").write_text(capsys.readouterr().out, encoding="utf-8")
    assert not run_pipx_cli(["uninject", "pycowsay", "pbr"])

    assert not run_pipx_cli(["install-all", str(spec_file)])

    assert list(PipxMetadata(CTX.venvs / "pycowsay").injected_packages) == []


def test_install_all_installs_entries_before_a_malformed_one(spec_file: Path) -> None:
    spec = json.loads(spec_file.read_text(encoding="utf-8"))
    spec["venvs"] = {"pycowsay": spec["venvs"]["pycowsay"], "malformed": {}}
    spec_file.write_text(json.dumps(spec), encoding="utf-8")

    exit_code: Final[int] = run_pipx_cli(["install-all", str(spec_file)])

    assert (exit_code, sorted(venv_dir.name for venv_dir in CTX.venvs.iterdir() if venv_dir.is_dir())) == (
        1,
        ["pycowsay"],
    )


def test_install_all_gives_shared_man_page_to_the_first_venv(
    make_snapshot: Callable[[list[list[str]]], Path],
    before_venv_subprocess: Callable[[Path, Callable[[], None]], None],
) -> None:
    spec_file: Final[Path] = make_snapshot([["install", "pycowsay"], ["install", "pycowsay", "--suffix=_x"]])
    venv_names: Final[list[str]] = list(json.loads(spec_file.read_text(encoding="utf-8"))["venvs"])
    hold_first_venv_until_others_start(before_venv_subprocess, venv_names)
    first: Final[Path] = CTX.venvs / venv_names[0]

    assert not run_pipx_cli(["install-all", str(spec_file)])

    assert (CTX.man_dir / "man6" / "pycowsay.6").resolve().is_relative_to(first)


_SKIP_IF_NO_UV: Final[pytest.MarkDecorator] = pytest.mark.skipif(
    shutil.which("uv") is None, reason="uv binary not on PATH"
)


@pytest.mark.parametrize(
    ("recorded_backend", "backend"),
    [
        pytest.param("uv", "uv", id="keep-uv", marks=_SKIP_IF_NO_UV),
        pytest.param("pip", "pip", id="keep-pip"),
        pytest.param("uv", "pip", id="switch-to-pip", marks=_SKIP_IF_NO_UV),
        pytest.param("pip", "uv", id="switch-to-uv", marks=_SKIP_IF_NO_UV),
    ],
)
def test_install_all_drops_editable_value(
    make_snapshot: Callable[[list[list[str]]], Path], recorded_backend: str, backend: str
) -> None:
    spec_file: Final[Path] = make_snapshot([["install", "--backend", recorded_backend, "pycowsay"]])
    spec = json.loads(spec_file.read_text(encoding="utf-8"))
    spec["venvs"]["pycowsay"]["metadata"]["main_package"]["pip_args"] = ["--editable", "--pre"]
    spec_file.write_text(json.dumps(spec), encoding="utf-8")

    exit_code: Final[int] = run_pipx_cli(["install-all", "--backend", backend, str(spec_file)])

    metadata: Final[PipxMetadata] = PipxMetadata(CTX.venvs / "pycowsay")
    assert (exit_code, metadata.backend, metadata.main_package.pip_args) == (0, backend, [])
