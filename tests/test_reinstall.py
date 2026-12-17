from __future__ import annotations

import errno
import importlib
import json
import os
import shutil
import signal
import subprocess
import sys
from dataclasses import dataclass, replace
from pathlib import Path
from typing import TYPE_CHECKING, Final

import pytest

from harness import (
    PIPX_METADATA_LEGACY_VERSIONS,
    SKIP_IF_WINDOWS,
    app_name,
    drop_extra_app,
    file_or_symlink,
    mock_legacy_venv,
    module_version,
    run_pipx_cli,
    write_import_probe,
    write_wheel,
)
from package_info import PKG
from pipx import paths
from pipx.commands import common, transaction
from pipx.paths import CTX
from pipx.pipx_metadata_file import PIPX_INFO_FILENAME, PackageInfo, PipxMetadata
from pipx.redact import redact_url_credentials
from pipx.replay_constraints import ReplaySource, bind_replay_sources, replay_source_args, replay_source_constraint
from pipx.trash import rmdir
from pipx.util import PipxError, get_venv_paths
from pipx.venv import Venv

if TYPE_CHECKING:
    from collections.abc import Callable

    from pytest_mock import MockerFixture, MockType

    from pipx.pipx_metadata_file import PackageResources


@pytest.mark.usefixtures("pipx_temp_env")
def test_reinstall() -> None:
    assert not run_pipx_cli(["install", "pycowsay"])
    assert not run_pipx_cli(["reinstall", "--python", sys.executable, "pycowsay"])


@pytest.mark.skipif(shutil.which("uv") is None, reason="uv binary not on PATH")
@pytest.mark.usefixtures("pipx_temp_env")
@pytest.mark.parametrize(
    ("source", "target", "command"),
    [
        pytest.param(("uv", "--default-index"), ("pip", "--index-url"), ["reinstall", "pycowsay"], id="uv-to-pip"),
        pytest.param(
            ("pip", "--progress-bar off --index-url"), ("uv", "--default-index"), ["reinstall-all"], id="pip-to-uv"
        ),
    ],
)
def test_reinstall_translates_indexes_when_changing_backends(
    pipx_local_pypiserver: str, *, source: tuple[str, str], target: tuple[str, str], command: list[str]
) -> None:
    source_backend, source_option = source
    pip_args: Final[str] = f"--pip-args={source_option} {pipx_local_pypiserver}"
    assert not run_pipx_cli(["install", "--backend", source_backend, "pycowsay", pip_args])
    assert not run_pipx_cli(["inject", "pycowsay", "isort", pip_args])

    target_backend, target_option = target
    assert not run_pipx_cli([*command, "--backend", target_backend])

    recorded: Final[PipxMetadata] = PipxMetadata(CTX.venvs / "pycowsay")
    assert (recorded.backend, recorded.main_package.pip_args, recorded.injected_packages["isort"].pip_args) == (
        target_backend,
        [target_option, pipx_local_pypiserver],
        [target_option, pipx_local_pypiserver],
    )


@pytest.mark.skipif(shutil.which("uv") is None, reason="uv binary not on PATH")
@pytest.mark.usefixtures("pipx_temp_env")
def test_reinstall_refuses_untranslatable_uv_configuration(capsys: pytest.CaptureFixture[str]) -> None:
    assert not run_pipx_cli(["install", "--backend", "uv", "--pip-args=--no-config", "pycowsay"])
    metadata: Final[Path] = CTX.venvs / "pycowsay" / PIPX_INFO_FILENAME
    recorded: Final[bytes] = metadata.read_bytes()
    capsys.readouterr()

    assert run_pipx_cli(["reinstall", "--backend", "pip", "pycowsay"]) == 1

    assert "recorded index option --no-config has no pip equivalent" in " ".join(capsys.readouterr().err.split())
    assert metadata.read_bytes() == recorded


@pytest.fixture
def preinstalled_app(
    pipx_temp_env: None,  # ruff:ignore[unused-function-argument]  # the temp env must be active while installing
    tmp_path: Path,
) -> tuple[Path, Path]:
    toolkit: Final[Path] = write_wheel(tmp_path, "acme_toolkit", "1.0")
    application: Final[Path] = write_wheel(tmp_path, "acme_app", "1.0", requires=("acme-toolkit",))
    assert not run_pipx_cli(["install", "--preinstall", str(toolkit), str(application)])
    return toolkit, application


@pytest.mark.parametrize(
    "rebuild",
    [
        pytest.param(["reinstall", "acme-app"], id="reinstall"),
        pytest.param(["reinstall-all"], id="reinstall-all"),
    ],
)
@pytest.mark.parametrize(
    "options", [pytest.param([], id="default"), pytest.param(["--assume-no-preinstalls"], id="confirmed")]
)
def test_rebuild_keeps_preinstalled_package(
    preinstalled_app: tuple[Path, Path], rebuild: list[str], options: list[str]
) -> None:
    toolkit, _application = preinstalled_app
    expected: Final[tuple[list[str], list[str]]] = (
        ["acme_toolkit-1.0.dist-info"],
        [str(toolkit.resolve())],
    )
    assert _recorded_preinstall() == expected

    # upgrade leaves the environment in place and must keep both the wheel and the record
    assert not run_pipx_cli(["upgrade", "acme-app"])
    assert _recorded_preinstall() == expected

    assert not run_pipx_cli([*rebuild, *options])

    assert _recorded_preinstall() == expected


def _recorded_preinstall() -> tuple[list[str], list[str] | None]:
    return (
        sorted(path.name for path in (CTX.venvs / "acme-app").rglob("acme_toolkit-*.dist-info")),
        PipxMetadata(CTX.venvs / "acme-app").main_package.preinstall_packages,
    )


@pytest.mark.usefixtures("pipx_temp_env")
def test_reinstall_separates_preinstall_from_editable_app(empty_project: Path, tmp_path: Path) -> None:
    toolkit: Final[Path] = write_wheel(tmp_path, "acme_toolkit", "1.0")
    assert not run_pipx_cli(["install", "--preinstall", str(toolkit), str(empty_project)])
    assert not run_pipx_cli(["install", "--force", "--editable", str(empty_project)])

    assert not run_pipx_cli(["reinstall", "empty-project"])

    venv: Final[Path] = CTX.venvs / "empty-project"
    main: Final[PackageInfo] = PipxMetadata(venv).main_package
    assert ("--editable" in main.pip_args, list(venv.rglob("acme_toolkit-*.dist-info")) != []) == (True, True)


@pytest.mark.parametrize(
    "backend",
    [
        pytest.param("pip", id="pip"),
        pytest.param("uv", id="uv", marks=pytest.mark.skipif(shutil.which("uv") is None, reason="uv is not installed")),
    ],
)
def test_install_all_replays_preinstall_package(
    preinstalled_app: tuple[Path, Path], capsys: pytest.CaptureFixture[str], tmp_path: Path, backend: str
) -> None:
    toolkit, _application = preinstalled_app
    capsys.readouterr()
    assert not run_pipx_cli(["list", "--json"])
    (spec_file := tmp_path / "pipx.json").write_text(capsys.readouterr().out, encoding="utf-8")
    assert not run_pipx_cli(["uninstall", "acme-app"])

    assert not run_pipx_cli(["install-all", "--backend", backend, str(spec_file)])

    assert _recorded_preinstall() == (["acme_toolkit-1.0.dist-info"], [str(toolkit.resolve())])


def test_reinstall_refuses_changeable_preinstall_source(
    preinstalled_app: tuple[Path, Path], mocker: MockerFixture, capsys: pytest.CaptureFixture[str]
) -> None:
    toolkit, _application = preinstalled_app
    mocker.patch(
        "pipx.package_specifier.changeable_by_others",
        autospec=True,
        side_effect=lambda path: toolkit if path == toolkit else None,
    )

    assert run_pipx_cli(["reinstall", "acme-app"]) == 1

    assert "refusing to replay a preinstall source another account can change" in capsys.readouterr().err
    assert _recorded_preinstall() == (["acme_toolkit-1.0.dist-info"], [str(toolkit.resolve())])


@pytest.mark.parametrize("version", ["0.12", "0.13"])
def test_incomplete_rebuild_requires_original_preinstall_sources(
    preinstalled_app: tuple[Path, Path],
    capsys: pytest.CaptureFixture[str],
    tmp_path: Path,
    version: str,
) -> None:
    toolkit, _application = preinstalled_app
    record = CTX.venvs / "acme-app" / PIPX_INFO_FILENAME
    metadata = json.loads(record.read_text(encoding="utf-8"))
    del metadata["main_package"]["preinstall_packages"]
    metadata["pipx_metadata_version"] = version
    record.write_text(json.dumps(metadata), encoding="utf-8")

    assert run_pipx_cli(["reinstall", "acme-app"]) == 1
    assert ("this record has no preinstall history" in capsys.readouterr().err, _recorded_preinstall()) == (
        True,
        (["acme_toolkit-1.0.dist-info"], None),
    )

    assert not run_pipx_cli(["list", "--json"])
    snapshot = json.loads(capsys.readouterr().out)
    snapshot["venvs"]["acme-app"]["metadata"]["main_package"]["preinstall_packages"] = [str(toolkit)]
    path = tmp_path / "snapshot.json"
    path.write_text(json.dumps(snapshot), encoding="utf-8")
    assert not run_pipx_cli(["install-all", "--force", str(path)])
    assert _recorded_preinstall() == (["acme_toolkit-1.0.dist-info"], [str(toolkit.resolve())])


@pytest.mark.parametrize(
    "rebuild",
    [
        pytest.param(["reinstall", "pycowsay"], id="reinstall"),
        pytest.param(["reinstall-all"], id="reinstall-all"),
    ],
)
def test_legacy_rebuild_requires_confirmation(
    legacy_record: Path, rebuild: list[str], capsys: pytest.CaptureFixture[str]
) -> None:
    assert run_pipx_cli(rebuild) == 1
    assert "--assume-no-preinstalls" in capsys.readouterr().err
    assert not run_pipx_cli([*rebuild, "--assume-no-preinstalls"])

    assert json.loads(legacy_record.read_text(encoding="utf-8"))["main_package"]["preinstall_packages"] == []


@pytest.fixture
def legacy_record(pipx_temp_env: None) -> Path:
    del pipx_temp_env
    assert not run_pipx_cli(["install", "pycowsay"])
    record = CTX.venvs / "pycowsay" / PIPX_INFO_FILENAME
    metadata = json.loads(record.read_text(encoding="utf-8"))
    del metadata["main_package"]["preinstall_packages"]
    metadata["pipx_metadata_version"] = "0.12"
    record.write_text(json.dumps(metadata), encoding="utf-8")
    return record


def test_reinstall_confirms_missing_history_after_pin(legacy_record: Path) -> None:
    assert not run_pipx_cli(["pin", "pycowsay"])
    assert not run_pipx_cli(["unpin", "pycowsay"])
    rewritten = json.loads(legacy_record.read_text(encoding="utf-8"))
    assert (rewritten["pipx_metadata_version"], "preinstall_packages" in rewritten["main_package"]) == ("0.13", False)

    assert not run_pipx_cli(["reinstall", "--assume-no-preinstalls", "pycowsay"])

    assert json.loads(legacy_record.read_text(encoding="utf-8"))["main_package"]["preinstall_packages"] == []


@SKIP_IF_WINDOWS
@pytest.mark.parametrize(
    "command",
    [
        pytest.param(["reinstall", "pycowsay"], id="reinstall"),
        pytest.param(["install", "--force", "pycowsay"], id="force"),
    ],
)
@pytest.mark.usefixtures("pipx_temp_env")
def test_rebuild_requires_a_protected_recorded_lock(
    make_pylock: Callable[[str, str], Path], capsys: pytest.CaptureFixture[str], command: list[str]
) -> None:
    lock = make_pylock("pycowsay", "0.0.0.2")
    assert not run_pipx_cli(["install", "--lock", str(lock), "pycowsay"])
    lock.chmod(0o660)
    assert run_pipx_cli(command) == 1
    assert (
        "refusing to replay a recorded source" in capsys.readouterr().err,
        (CTX.bin_dir / app_name("pycowsay")).is_file(),
    ) == (True, True)


@SKIP_IF_WINDOWS
@pytest.mark.parametrize("command", ["reinstall", "upgrade"])
def test_replay_requires_a_protected_local_app(
    preinstalled_app: tuple[Path, Path], capsys: pytest.CaptureFixture[str], command: str
) -> None:
    toolkit, application = preinstalled_app
    application.chmod(0o660)

    assert run_pipx_cli([command, "acme-app"]) == 1

    assert (str(application) in capsys.readouterr().err, _recorded_preinstall()) == (
        True,
        (["acme_toolkit-1.0.dist-info"], [str(toolkit.resolve())]),
    )


@pytest.mark.usefixtures("preinstalled_app")
def test_reinstall_keeps_the_environment_when_a_preinstall_source_needs_a_wheel(
    empty_project: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    venv_dir: Final[Path] = CTX.venvs / "acme-app"
    metadata: Final[PipxMetadata] = PipxMetadata(venv_dir)
    recorded: Final[list[str]] = [str(empty_project.resolve())]
    metadata.main_package = replace(metadata.main_package, preinstall_packages=recorded)
    metadata.write()

    assert run_pipx_cli(["reinstall", "acme-app"]) == 1

    assert (
        "recorded local preinstall sources must be built wheels" in capsys.readouterr().err,
        _recorded_preinstall(),
    ) == (True, (["acme_toolkit-1.0.dist-info"], recorded))


def test_force_reinstall_resolves_new_dependencies_with_preinstall_packages(
    preinstalled_app: tuple[Path, Path], tmp_path: Path
) -> None:
    toolkit, _application = preinstalled_app
    wheelhouse: Final[Path] = tmp_path / "wheelhouse"
    newer_toolkit: Final[Path] = write_wheel(tmp_path, "acme_toolkit", "2.0")
    write_wheel(wheelhouse, "acme_helper", "2.0")
    write_wheel(wheelhouse, "acme_app", "2.0", requires=("acme-toolkit", "acme-helper==2.0"))

    assert not run_pipx_cli([
        "install",
        "--force",
        "--preinstall",
        str(toolkit),
        "--preinstall",
        str(newer_toolkit),
        f"--pip-args=--no-index --find-links='{wheelhouse}'",
        "acme-app>=1",
    ])

    venv_dir: Final[Path] = CTX.venvs / "acme-app"
    assert (
        PipxMetadata(venv_dir).main_package.package_version,
        sorted(path.name for path in venv_dir.rglob("acme_helper-*.dist-info")),
        _recorded_preinstall(),
    ) == (
        "2.0",
        ["acme_helper-2.0.dist-info"],
        (["acme_toolkit-2.0.dist-info"], [str(toolkit.resolve()), str(newer_toolkit.resolve())]),
    )


def test_manifest_sync_replays_preinstall_package(preinstalled_app: tuple[Path, Path], tmp_path: Path) -> None:
    toolkit, application = preinstalled_app
    (tmp_path / "pipx.toml").write_text(
        "\n".join([
            "[project]",
            'name = "pipx-tools"',
            'version = "1"',
            "dependencies = []",
            "",
            "[dependency-groups]",
            f'acme-app = ["acme-app @ {application.as_uri()}"]',
            "",
            "[tool.pipx]",
            'version = "1.0"',
            "",
        ]),
        encoding="utf-8",
    )

    assert not run_pipx_cli(["manifest", "sync", str(tmp_path / "pipx.toml")])

    assert _recorded_preinstall() == (["acme_toolkit-1.0.dist-info"], [str(toolkit.resolve())])


@pytest.mark.usefixtures("pipx_temp_env")
def test_reinstall_resolves_recorded_relative_find_links_in_venv(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    assert not run_pipx_cli(["install", "--backend", "pip", "pycowsay"])
    venv_dir: Final[Path] = CTX.venvs / "pycowsay"
    metadata: Final[PipxMetadata] = PipxMetadata(venv_dir)
    metadata.main_package = replace(metadata.main_package, pip_args=["--find-links", "wheels"])
    metadata.write()
    monkeypatch.chdir(tmp_path)

    assert not run_pipx_cli(["reinstall", "pycowsay"])

    assert PipxMetadata(venv_dir).main_package.pip_args == ["--find-links", str((venv_dir / "wheels").resolve())]


@SKIP_IF_WINDOWS
def test_reinstall_refuses_recorded_find_links_writable_by_others(
    shared_find_links: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    capsys.readouterr()

    assert run_pipx_cli(["reinstall", "pycowsay"])

    assert (
        f"another account can change {shared_find_links}, and with it what gets installed." in capsys.readouterr().err
    )


@SKIP_IF_WINDOWS
@pytest.mark.parametrize("option", ["--find-links", "--index-url", "--cert"])
@pytest.mark.usefixtures("pipx_temp_env")
def test_reinstall_checks_the_original_recorded_path(
    tmp_path: Path, capsys: pytest.CaptureFixture[str], option: str
) -> None:
    assert not run_pipx_cli(["install", "--backend", "pip", "pycowsay"])
    (source := tmp_path / "source").mkdir()
    (directory := tmp_path / "links").mkdir()
    (alias := directory / "local-source").symlink_to(source, target_is_directory=True)
    metadata = PipxMetadata(CTX.venvs / "pycowsay")
    metadata.main_package = replace(metadata.main_package, pip_args=[option, str(alias)])
    metadata.write()
    directory.chmod(0o770)

    assert run_pipx_cli(["reinstall", "pycowsay"]) == 1

    assert f"another account can change {directory}" in capsys.readouterr().err


@pytest.fixture
def shared_find_links(
    pipx_temp_env: None,  # ruff:ignore[unused-function-argument]  # the temp env must be active while installing
    tmp_path: Path,
) -> Path:
    assert not run_pipx_cli(["install", "--backend", "pip", "pycowsay"])
    (shared := tmp_path.resolve() / "shared").mkdir()
    shared.chmod(0o777)
    metadata: Final[PipxMetadata] = PipxMetadata(CTX.venvs / "pycowsay")
    metadata.main_package = replace(metadata.main_package, pip_args=["--find-links", str(shared / "wheels")])
    metadata.write()
    return shared


@SKIP_IF_WINDOWS
@pytest.mark.usefixtures("shared_find_links")
def test_reinstall_keeps_environment_of_refused_find_links() -> None:
    metadata_file: Final[Path] = CTX.venvs / "pycowsay" / PIPX_INFO_FILENAME
    recorded: Final[bytes] = metadata_file.read_bytes()

    run_pipx_cli(["reinstall", "pycowsay"])

    assert metadata_file.read_bytes() == recorded


@pytest.fixture
def running_venv(
    pipx_temp_env: None,  # ruff:ignore[unused-function-argument]  # the temp env must be active while installing
    run_from_venv: Callable[[Path], None],
) -> Path:
    assert not run_pipx_cli(["install", "pycowsay"])
    venv_dir: Final[Path] = CTX.venvs / "pycowsay"
    run_from_venv(venv_dir)
    return venv_dir


def test_reinstall_self_imports_submodules_of_the_running_version(running_venv: Path) -> None:
    assert not run_pipx_cli(["reinstall", "--python", sys.executable, "pycowsay"])
    write_import_probe(running_venv, "new")

    assert importlib.import_module("running_probe.late").VALUE == "old"


@pytest.mark.skipif(sys.version_info < (3, 15), reason="lazy imports require Python 3.15")
def test_reinstall_self_resolves_lazy_imports_from_the_running_version(running_venv: Path) -> None:
    namespace: Final[dict[str, Callable[[], str]]] = {}
    exec(  # ruff:ignore[exec-builtin]  # keep Python 3.15 syntax parseable on older versions
        "lazy from running_probe import late\ndef value():\n    return late.VALUE\n", namespace
    )

    assert not run_pipx_cli(["reinstall", "--python", sys.executable, "pycowsay"])
    write_import_probe(running_venv, "new")

    assert namespace["value"]() == "old"


def test_reinstall_self_failure_imports_from_the_restored_venv(running_venv: Path, tmp_path: Path) -> None:
    metadata: Final[PipxMetadata] = PipxMetadata(running_venv)
    metadata.main_package = replace(metadata.main_package, package_or_url=str(tmp_path / "missing"))
    metadata.write()

    assert run_pipx_cli(["reinstall", "--python", sys.executable, "pycowsay"])

    assert importlib.import_module("running_probe.late").VALUE == "old"


@SKIP_IF_WINDOWS
@pytest.mark.parametrize("backend", [pytest.param("pip", id="pip"), pytest.param("uv", id="uv")])
@pytest.mark.usefixtures("pipx_temp_env")
def test_reinstall_private_script_with_dependent_injection(inline_script: Path, backend: str) -> None:
    inline_script.chmod(0o600)
    assert not run_pipx_cli(["install", "--backend", backend, "--app", "greet", str(inline_script)])
    wheel = write_wheel(inline_script.parent, "plug", "1.0", ("greet",))
    assert not run_pipx_cli(["inject", "greet", str(wheel)])

    assert not run_pipx_cli(["reinstall", "greet"])

    environment = CTX.venvs / "greet"
    metadata = PipxMetadata(environment)
    (installed,) = environment.glob("**/_pipx_script_greet/_script.py")
    assert (
        metadata.main_package.package_or_url,
        metadata.main_package.expected_apps,
        metadata.injected_packages["plug"].package_or_url,
        installed.read_bytes(),
        installed.stat().st_mode & 0o077,
        environment.stat().st_mode & 0o077,
    ) == (str(inline_script), ["greet"], str(wheel), inline_script.read_bytes(), 0, 0)


@SKIP_IF_WINDOWS
@pytest.mark.parametrize("backend", [pytest.param("pip", id="pip"), pytest.param("uv", id="uv")])
@pytest.mark.usefixtures("pipx_temp_env")
def test_reinstall_private_injected_script_with_dependent_package(
    inline_script: Path, empty_project_wheel: Path, backend: str
) -> None:
    inline_script.chmod(0o600)
    assert not run_pipx_cli(["install", "--backend", backend, str(empty_project_wheel)])
    wheel = write_wheel(inline_script.parent, "plug", "1.0", ("hello",))
    assert not run_pipx_cli(["inject", "empty-project", str(inline_script), str(wheel)])

    assert not run_pipx_cli(["reinstall", "empty-project"])

    environment = CTX.venvs / "empty-project"
    records = PipxMetadata(environment).injected_packages
    (installed,) = environment.glob("**/_pipx_script_hello/_script.py")
    assert (records["hello"].package_or_url, records["plug"].package_or_url, installed.stat().st_mode & 0o077) == (
        str(inline_script),
        str(wheel),
        0,
    )


@SKIP_IF_WINDOWS
@pytest.mark.parametrize(
    ("backend", "option"), [pytest.param("pip", "--report", id="pip"), pytest.param("uv", "--target", id="uv")]
)
@pytest.mark.usefixtures("pipx_temp_env")
def test_replay_private_script_refuses_a_consumer_output_override(
    inline_script: Path, backend: str, option: str
) -> None:
    inline_script.chmod(0o600)
    assert not run_pipx_cli(["install", "--backend", backend, str(inline_script)])
    venv = Venv(CTX.venvs / "hello")
    output = inline_script.parent / "installer-output"
    wheel = write_wheel(inline_script.parent, "plug", "1.0", ("hello",))
    with bind_replay_sources(venv.root, [ReplaySource("hello", str(inline_script), [], None)], None):
        args = replay_source_args(venv, "plug", [option, str(output)])
        with pytest.raises(PipxError, match=f"Cannot use {option} when installing a private script"):
            venv.install_unmanaged_packages([str(wheel)], args, None)
    assert not output.exists()


@pytest.mark.usefixtures("pipx_temp_env")
def test_reinstall_injections_with_cyclic_dependencies(tmp_path: Path) -> None:
    tool = write_wheel(tmp_path, "tool", "1")
    first = write_wheel(tmp_path, "first", "1", ("second==2",))
    second = write_wheel(tmp_path, "second", "2", ("first==1",))
    assert not run_pipx_cli(["install", str(tool)])
    assert not run_pipx_cli([
        "inject",
        "tool",
        str(first),
        str(second),
        f"--pip-args=--no-index --find-links='{tmp_path}'",
    ])
    environment = CTX.venvs / "tool"
    (before := environment / "before-reinstall").touch()

    assert not run_pipx_cli(["reinstall", "tool"])

    records = PipxMetadata(environment).injected_packages
    assert (
        before.exists(),
        {name: (record.package_version, record.package_or_url) for name, record in records.items()},
    ) == (False, {"first": ("1", str(first)), "second": ("2", str(second))})


@pytest.mark.parametrize(
    ("spec", "message"),
    [
        pytest.param(
            "plug @ https://packages.invalid/${WHEEL}/plug.tar.gz",
            "Use an explicit wheel URL",
            id="unexpanded-variable",
        ),
        pytest.param(
            "plug @ https://user:sample@packages.invalid/plug.tar.gz", "Use a credential helper", id="credentials"
        ),
    ],
)
def test_replay_refuses_unresolved_or_credentialed_sources(
    installed_pycowsay: Path, tmp_path: Path, spec: str, message: str
) -> None:
    with pytest.raises(PipxError, match=message) as error:
        replay_source_constraint(Venv(installed_pycowsay), ReplaySource("plug", spec, [], None), spec, tmp_path)
    assert "sample" not in str(error.value)


def test_replay_rejects_invalid_recorded_distribution_name(installed_pycowsay: Path) -> None:
    venv = Venv(installed_pycowsay)
    with (
        bind_replay_sources(venv.root, [ReplaySource("plug?", "plug", [], None)], None),
        pytest.raises(PipxError, match="without a valid distribution name"),
    ):
        replay_source_args(venv, None, [])


def test_locked_environment_rejects_a_separate_injection(tmp_path: Path) -> None:
    lock = tmp_path / "tool.lock"
    with (
        pytest.raises(PipxError, match="Cannot replay injections into locked environment tool") as error,
        bind_replay_sources(tmp_path / "tool", [ReplaySource("plug", "plug", [], None)], lock),
    ):
        pytest.fail("replay started before the lock was checked")
    assert lock.name in str(error.value)


@pytest.mark.usefixtures("pipx_temp_env")
def test_reinstall_inline_script(inline_script: Path) -> None:
    assert not run_pipx_cli(["install", str(inline_script)])
    inline_script.write_text(
        inline_script.read_text(encoding="utf-8").replace("installed", "reinstalled"),
        encoding="utf-8",
    )

    assert not run_pipx_cli(["reinstall", "--python", sys.executable, "hello"])

    assert (
        subprocess.run([CTX.bin_dir / app_name("hello")], check=True, capture_output=True, text=True).stdout
        == "reinstalled\n"
    )


@pytest.mark.usefixtures("pipx_temp_env")
def test_reinstall_preserves_cooldowns(
    package_cache_dir: Path,
    empty_project_wheel: Path,
    caplog: pytest.LogCaptureFixture,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    pip_args: Final[str] = f"--pip-args=--no-index --find-links={package_cache_dir}"
    assert not run_pipx_cli(["install", "--cooldown", "7", pip_args, "pycowsay"])
    assert not run_pipx_cli(["inject", "--cooldown", "5", pip_args, "pycowsay", str(empty_project_wheel)])
    caplog.clear()
    monkeypatch.setattr("pipx.main._COOLDOWN", 3)  # PIPX_COOLDOWN=3 must not replace the recorded cooldowns

    assert not run_pipx_cli(["reinstall", "--python", sys.executable, "pycowsay"])

    metadata: Final[PipxMetadata] = PipxMetadata(CTX.venvs / "pycowsay")
    assert (
        "--uploaded-prior-to P7D" in caplog.text,
        "--uploaded-prior-to P5D" in caplog.text,
        metadata.main_package.cooldown_days,
        metadata.injected_packages["empty-project"].cooldown_days,
    ) == (True, True, 7, 5)


@pytest.mark.usefixtures("pipx_temp_env")
def test_reinstall_pylock_restores_source_after_build_failure(
    make_pylock: Callable[[str, str], Path],
    make_project_with_dependency: Callable[[str], Path],
    capsys: pytest.CaptureFixture[str],
) -> None:
    project: Final[Path] = make_project_with_dependency("pycowsay==0.0.0.2")
    lock_file: Final[Path] = make_pylock("pycowsay", "0.0.0.2")
    assert not run_pipx_cli(["install", "--lock", str(lock_file), str(project)])
    capsys.readouterr()
    pyproject: Final[Path] = project / "pyproject.toml"
    pyproject.write_text(
        pyproject.read_text(encoding="utf-8").replace("flit_core.buildapi", "missing"),
        encoding="utf-8",
    )

    assert run_pipx_cli(["reinstall", "empty-project"])

    metadata: Final[PackageInfo] = PipxMetadata(CTX.venvs / "empty-project").main_package
    err: Final[str] = capsys.readouterr().err
    assert (
        "Reinstall failed; restored empty-project" in err,
        "Traceback" in err,
        metadata.package_version,
        metadata.lock_file,
        (CTX.bin_dir / app_name("empty-project")).exists(),
    ) == (True, False, "0.1.0", lock_file.resolve(), True)


@pytest.mark.usefixtures("pipx_temp_env")
def test_reinstall_failure_wraps_its_message_and_shows_installer_lines_once(
    make_project_with_dependency: Callable[[str], Path],
    capsys: pytest.CaptureFixture[str],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    project: Final[Path] = make_project_with_dependency("pycowsay==0.0.0.2")
    assert not run_pipx_cli(["install", str(project)])
    pyproject: Final[Path] = project / "pyproject.toml"
    pyproject.write_text(
        pyproject.read_text(encoding="utf-8").replace("pycowsay==0.0.0.2", "no-such-dependency-for-pipx"),
        encoding="utf-8",
    )
    capsys.readouterr()
    monkeypatch.setenv("COLUMNS", "40")

    assert run_pipx_cli(["reinstall", "empty-project"])

    err: Final[str] = capsys.readouterr().err
    assert ("Error installing empty-project from\nspec '" in err, err.count("ERROR: Could not find")) == (True, 1)


@pytest.mark.usefixtures("pipx_temp_env")
def test_reinstall_json_failure_reports_unwrapped_message_then_installer_lines(
    make_project_with_dependency: Callable[[str], Path],
    capsys: pytest.CaptureFixture[str],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    project: Final[Path] = make_project_with_dependency("pycowsay==0.0.0.2")
    assert not run_pipx_cli(["install", str(project)])
    pyproject: Final[Path] = project / "pyproject.toml"
    pyproject.write_text(
        pyproject.read_text(encoding="utf-8").replace("pycowsay==0.0.0.2", "no-such-dependency-for-pipx"),
        encoding="utf-8",
    )
    capsys.readouterr()
    monkeypatch.setenv("COLUMNS", "40")

    assert run_pipx_cli(["reinstall", "--output", "json", "empty-project"])

    lines: Final[list[str]] = json.loads(capsys.readouterr().out)["errors"][0]["message"].splitlines()
    assert (lines[0], [line.partition(":")[0] for line in lines[1:]]) == (
        f"Error installing empty-project from spec {str(project)!r}.",
        ["ERROR", "ERROR"],
    )


@SKIP_IF_WINDOWS
@pytest.mark.usefixtures("pipx_temp_env")
def test_reinstall_global() -> None:
    assert not run_pipx_cli(["install", "--global", "pycowsay"])
    assert not run_pipx_cli(["reinstall", "--global", "--python", sys.executable, "pycowsay"])


@pytest.mark.usefixtures("pipx_temp_env")
def test_reinstall_nonexistent(capsys: pytest.CaptureFixture[str]) -> None:
    assert run_pipx_cli(["reinstall", "--python", sys.executable, "nonexistent"])

    assert "Nothing to reinstall for nonexistent" in capsys.readouterr().out


@pytest.mark.parametrize("metadata_version", [version for version in PIPX_METADATA_LEGACY_VERSIONS if version])
@pytest.mark.usefixtures("pipx_temp_env")
def test_reinstall_legacy_venv(metadata_version: str | None) -> None:
    assert not run_pipx_cli(["install", "pycowsay"])
    mock_legacy_venv("pycowsay", metadata_version=metadata_version)

    assert not run_pipx_cli(["reinstall", "--python", sys.executable, "pycowsay"])


def _record_from_newer_pipx(venv_dir: Path) -> None:
    record: Final[Path] = venv_dir / PIPX_INFO_FILENAME
    record.write_text(
        json.dumps(json.loads(record.read_text(encoding="utf-8")) | {"pipx_metadata_version": "99.0"}), encoding="utf-8"
    )


def _killed_before_recording(venv_dir: Path) -> None:
    (venv_dir / PIPX_INFO_FILENAME).unlink()
    (venv_dir / "pipx_unfinished").touch()


def _killed_before_installing(venv_dir: Path) -> None:
    (venv_dir / PIPX_INFO_FILENAME).unlink()
    for dist_info in venv_dir.rglob("pycowsay-*.dist-info"):
        shutil.rmtree(dist_info)


def _killed_while_creating(venv_dir: Path) -> None:
    shutil.rmtree(venv_dir)
    venv_dir.mkdir()
    (venv_dir / "pyvenv.cfg").touch()


@pytest.mark.parametrize(
    "lose_record",
    [
        pytest.param(_record_from_newer_pipx, id="record-from-newer-pipx"),
        pytest.param(lambda root: (root / PIPX_INFO_FILENAME).unlink(), id="missing"),
        pytest.param(_killed_before_recording, id="killed-before-recording"),
        pytest.param(_killed_before_installing, id="killed-before-installing"),
        pytest.param(_killed_while_creating, id="killed-while-creating"),
    ],
)
@pytest.mark.parametrize(
    "command",
    [pytest.param(["reinstall", "pycowsay"], id="reinstall"), pytest.param(["reinstall-all"], id="reinstall-all")],
)
@pytest.mark.usefixtures("pipx_temp_env")
def test_reinstall_refuses_to_guess_source_of_unrecorded_venv(
    capsys: pytest.CaptureFixture[str],
    mocker: MockerFixture,
    lose_record: Callable[[Path], None],
    command: list[str],
) -> None:
    assert not run_pipx_cli(["install", "pycowsay"])
    lose_record(CTX.venvs / "pycowsay")
    install: Final[MockType] = mocker.patch("pipx.commands.reinstall.install", autospec=True)
    capsys.readouterr()

    assert run_pipx_cli(command)

    assert (
        "Not reinstalling pycowsay. It has no internal pipx metadata" in capsys.readouterr().err,
        install.called,
        (CTX.venvs / "pycowsay").is_dir(),
    ) == (True, False, True)


@pytest.mark.parametrize(
    "command",
    [
        pytest.param(["reinstall", "pycowsay"], id="reinstall"),
        pytest.param(["repair", "pycowsay"], id="repair"),
        pytest.param(["install", "--force", "pycowsay"], id="install-force"),
        pytest.param(["runpip", "pycowsay", "list"], id="runpip"),
    ],
)
@pytest.mark.usefixtures("pipx_temp_env")
def test_old_interrupted_install_requires_the_original_source(
    command: list[str], capsys: pytest.CaptureFixture[str]
) -> None:
    assert not run_pipx_cli(["install", "pycowsay"])
    root: Final[Path] = CTX.venvs / "pycowsay"
    record: Final[Path] = root / PIPX_INFO_FILENAME
    original: Final[bytes] = record.read_bytes()
    (root / "pipx_unfinished").touch()
    capsys.readouterr()

    assert run_pipx_cli(command) == 1

    assert (
        "installation record cannot be verified" in " ".join(capsys.readouterr().err.split()),
        record.read_bytes(),
    ) == (True, original)


@pytest.mark.usefixtures("pipx_temp_env")
def test_reinstall_suffix() -> None:
    assert not run_pipx_cli(["install", "pycowsay", "--suffix=_x"])

    assert not run_pipx_cli(["reinstall", "--python", sys.executable, "pycowsay_x"])


@SKIP_IF_WINDOWS
@pytest.mark.usefixtures("pipx_temp_env")
def test_reinstall_keeps_a_dropped_app_name_taken_over_during_the_rebuild(
    make_wheel: Callable[[dict[str, str]], Path],
    before_venv_subprocess: Callable[[Path, Callable[[], None]], None],
    tmp_path: Path,
) -> None:
    def release(*apps: str) -> Path:
        entry_points: Final[str] = "".join(f"{app} = foo_bar_x:main\n" for app in apps)
        return make_wheel({
            "foo_bar_x.py": "def main() -> None:\n    pass\n",
            "foo_bar_x-1.dist-info/METADATA": "Metadata-Version: 2.1\nName: foo-bar-x\nVersion: 1\n",
            "foo_bar_x-1.dist-info/WHEEL": "Wheel-Version: 1.0\nRoot-Is-Purelib: true\nTag: py3-none-any\n",
            "foo_bar_x-1.dist-info/entry_points.txt": f"[console_scripts]\n{entry_points}",
            "foo_bar_x-1.dist-info/RECORD": "",
        })

    assert not run_pipx_cli(["install", str(release("tool", "shared"))])
    release("tool")
    shared: Final[Path] = CTX.bin_dir / "shared"
    (other := tmp_path / "other").touch()

    def take_over_dangling_name() -> None:
        if not shared.exists():
            shared.unlink()
            shared.symlink_to(other)

    before_venv_subprocess(CTX.venvs / "foo-bar-x", take_over_dangling_name)

    assert not run_pipx_cli(["reinstall", "foo-bar-x"])

    assert shared.resolve() == other.resolve()


@pytest.mark.parametrize(
    "symlinks", [pytest.param(True, id="symlink", marks=SKIP_IF_WINDOWS), pytest.param(False, id="copy")]
)
@pytest.mark.usefixtures("pipx_temp_env")
def test_reinstall_keeps_a_file_it_did_not_expose(
    dotted_app_wheel: Path, mocker: MockerFixture, symlinks: bool
) -> None:
    mocker.patch.object(common, "can_symlink", autospec=True, return_value=symlinks)
    CTX.bin_dir.mkdir(parents=True, exist_ok=True)
    (user_file := CTX.bin_dir / app_name("tool3.12")).write_text("mine", encoding="utf-8")
    assert not run_pipx_cli(["install", str(dotted_app_wheel)])

    assert not run_pipx_cli(["reinstall", "foo-bar-x"])

    assert (user_file.is_symlink(), user_file.read_text(encoding="utf-8")) == (False, "mine")


@pytest.mark.parametrize(
    "home_depth",
    [
        pytest.param(0, id="short-home"),
        # past the shebang length limit, installers start launchers with a /bin/sh trampoline that execs the interpreter
        pytest.param(3, id="long-home", marks=SKIP_IF_WINDOWS),
    ],
)
@pytest.mark.usefixtures("pipx_temp_env")
def test_reinstall_keeps_an_edited_copy(
    dotted_app_wheel: Path, mocker: MockerFixture, monkeypatch: pytest.MonkeyPatch, home_depth: int
) -> None:
    monkeypatch.setattr(paths, "OVERRIDE_PIPX_HOME", CTX.home.joinpath(*["h" * 200] * home_depth))
    CTX.make_local()
    mocker.patch.object(common, "can_symlink", autospec=True, return_value=False)
    assert not run_pipx_cli(["install", str(dotted_app_wheel)])
    exposed: Final[Path] = CTX.bin_dir / app_name("tool3.12")
    edited: Final[bytes] = exposed.read_bytes() + b"# edited\n"
    exposed.write_bytes(edited)

    assert not run_pipx_cli(["reinstall", "foo-bar-x"])

    assert exposed.read_bytes() == edited


@pytest.mark.usefixtures("pipx_temp_env")
def test_reinstall_refreshes_its_own_stale_copy_quietly(
    dotted_app_wheel: Path, mocker: MockerFixture, caplog: pytest.LogCaptureFixture
) -> None:
    mocker.patch.object(common, "can_symlink", autospec=True, return_value=False)
    assert not run_pipx_cli(["install", str(dotted_app_wheel)])
    exposed: Final[Path] = CTX.bin_dir / app_name("tool3.12")
    source: Final[Path] = get_venv_paths(CTX.venvs / "foo-bar-x")[0] / exposed.name
    source.write_bytes(source.read_bytes() + b"# stale\n")
    caplog.clear()

    assert not run_pipx_cli(["reinstall", "foo-bar-x"])

    assert f"Overwriting file {exposed}" not in caplog.text


@pytest.mark.usefixtures("pipx_temp_env")
def test_force_install_warns_when_overwriting_a_foreign_copy(
    dotted_app_wheel: Path, mocker: MockerFixture, caplog: pytest.LogCaptureFixture
) -> None:
    mocker.patch.object(common, "can_symlink", autospec=True, return_value=False)
    CTX.bin_dir.mkdir(parents=True)
    (exposed := CTX.bin_dir / app_name("tool3.12")).write_text("#!/elsewhere/bin/python\n", encoding="utf-8")

    assert not run_pipx_cli(["install", "--force", str(dotted_app_wheel)])

    assert f"Overwriting file {exposed}" in caplog.text


@pytest.mark.usefixtures("pipx_temp_env")
def test_reinstall_suffix_legacy_venv() -> None:
    assert not run_pipx_cli(["install", "pycowsay", "--suffix=_x"])
    mock_legacy_venv("pycowsay_x", metadata_version="0.1")

    assert not run_pipx_cli(["reinstall", "--python", sys.executable, "pycowsay_x"])


@pytest.mark.usefixtures("pipx_temp_env")
def test_reinstall_keeps_injected_package_suffix() -> None:
    assert not run_pipx_cli(["install", PKG["pycowsay"]["spec"], "--suffix=@1"])
    assert not run_pipx_cli(["inject", "pycowsay@1", PKG["black"]["spec"], "--with-suffix", "--include-apps"])

    assert not run_pipx_cli(["reinstall", "pycowsay@1"])

    assert sorted(path.name for path in CTX.bin_dir.iterdir()) == sorted(
        app_name(app) for app in ("black@1", "blackd@1", "pycowsay@1")
    )


@pytest.mark.usefixtures("pipx_temp_env")
def test_reinstall_specifier(capsys: pytest.CaptureFixture[str]) -> None:
    assert not run_pipx_cli(["install", "isort==5.6.4"])
    capsys.readouterr()

    assert not run_pipx_cli(["reinstall", "--python", sys.executable, "isort"])

    assert "installed package isort 5.6.4" in capsys.readouterr().out


@pytest.mark.usefixtures("pipx_temp_env")
def test_reinstall_preserves_included_dependency(local_extras_wheel: Path) -> None:
    assert not run_pipx_cli(["install", f"{local_extras_wheel}[tools]", "--include-resources-from", "pycowsay"])

    assert not run_pipx_cli(["reinstall", "--python", sys.executable, "repeatme"])

    metadata: Final[PackageInfo] = PipxMetadata(CTX.venvs / "repeatme").main_package
    assert (
        metadata.exposure.include_resources_from,
        (CTX.bin_dir / app_name("pycowsay")).exists(),
        (CTX.bin_dir / app_name("black")).exists(),
    ) == (["pycowsay"], True, False)


@SKIP_IF_WINDOWS
@pytest.mark.usefixtures("pipx_temp_env")
def test_reinstall_removes_stale_apps_after_success(capsys: pytest.CaptureFixture[str]) -> None:
    assert not run_pipx_cli(["install", "pycowsay"])
    capsys.readouterr()

    venv_dir: Final[Path] = CTX.venvs / "pycowsay"
    stale_app_name: Final[str] = app_name("removed-cowsay")
    (stale_app_path := get_venv_paths(venv_dir)[0] / stale_app_name).write_text("#!/bin/sh\n")
    stale_app_path.chmod(0o755)
    (stale_exposed_path := CTX.bin_dir / stale_app_name).symlink_to(stale_app_path)
    metadata: Final[PipxMetadata] = PipxMetadata(venv_dir)
    resources: Final[PackageResources] = metadata.main_package.resources
    metadata.main_package = replace(
        metadata.main_package,
        resources=replace(
            resources,
            apps=[*resources.apps, stale_app_name],
            app_paths=[*resources.app_paths, stale_app_path],
        ),
    )
    metadata.write()

    assert not run_pipx_cli(["reinstall", "--python", sys.executable, "pycowsay"])

    assert (stale_exposed_path.exists(), stale_exposed_path.is_symlink()) == (False, False)


@pytest.mark.usefixtures("pipx_temp_env")
def test_reinstall_summary_omits_an_app_the_rebuild_dropped(
    two_app_project: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    assert not run_pipx_cli(["install", str(two_app_project)])
    drop_extra_app(two_app_project)
    capsys.readouterr()

    assert not run_pipx_cli(["reinstall", "empty-project"])

    listed: Final[set[str]] = {line.strip() for line in capsys.readouterr().out.splitlines()}
    assert (
        sorted(path.name for path in CTX.bin_dir.iterdir()),
        f"- {app_name('empty-project')}" in listed,
        f"- {app_name('empty-project-extra')}" in listed,
    ) == ([app_name("empty-project")], True, False)


@SKIP_IF_WINDOWS
@pytest.mark.usefixtures("pipx_temp_env")
def test_reinstall_summary_reports_a_colliding_manual_page(capsys: pytest.CaptureFixture[str]) -> None:
    assert not run_pipx_cli(["install", "pycowsay"])
    name: Final[Path] = Path("man6", "pycowsay.6")
    page: Final[Path] = CTX.man_dir / name
    contents: Final[bytes] = page.read_bytes()
    page.unlink()
    page.write_bytes(contents)
    capsys.readouterr()

    assert not run_pipx_cli(["reinstall", "pycowsay"])

    listed: Final[set[str]] = {line.strip() for line in capsys.readouterr().out.splitlines()}
    assert (
        page.is_symlink(),
        page.read_bytes(),
        f"- {name}" in listed,
        f"- {name} (symlink missing or pointing to unexpected location)" in listed,
    ) == (False, contents, False, True)


@pytest.mark.usefixtures("pipx_temp_env")
def test_install_summary_reports_a_missing_manual_directory() -> None:
    assert not run_pipx_cli(["install", "pycowsay"])
    name: Final[Path] = Path("man6", "pycowsay.6")
    (page := CTX.man_dir / name).unlink()
    page.parent.rmdir()

    summary, _ = common.get_venv_summary(CTX.venvs / "pycowsay", new_install=True)

    assert f"- {name} (symlink missing or pointing to unexpected location)" in summary


@pytest.mark.parametrize(
    "spell", [pytest.param(lambda path: path, id="as-given"), pytest.param(lambda path: path.resolve(), id="resolved")]
)
@pytest.mark.usefixtures("pipx_temp_env")
def test_reinstall_with_path(capsys: pytest.CaptureFixture[str], tmp_path: Path, spell: Callable[[Path], Path]) -> None:
    assert run_pipx_cli(["reinstall", str(spell(tmp_path / "some" / "path"))])

    assert "Expected the name of an installed package" in capsys.readouterr().err.replace("\n", " ")


@pytest.mark.usefixtures("pipx_temp_env")
def test_reinstall_pinned_package_fails(capsys: pytest.CaptureFixture[str]) -> None:
    assert not run_pipx_cli(["install", "black"])
    assert not run_pipx_cli(["pin", "black"])

    assert run_pipx_cli(["reinstall", "black"])

    assert "Package black is pinned. Run `pipx unpin black` to unpin it first." in capsys.readouterr().err.replace(
        "\n", " "
    )


@pytest.mark.usefixtures("pipx_temp_env")
def test_reinstall_unpinned_package(capsys: pytest.CaptureFixture[str]) -> None:
    assert not run_pipx_cli(["install", "black"])
    assert not run_pipx_cli(["pin", "black"])
    assert not run_pipx_cli(["unpin", "black"])
    capsys.readouterr()

    assert not run_pipx_cli(["reinstall", "black"])

    assert "installed package black" in capsys.readouterr().out


@pytest.mark.usefixtures("pipx_temp_env")
def test_reinstall_keeps_injected_pin() -> None:
    assert not run_pipx_cli(["install", "pycowsay"])
    assert not run_pipx_cli(["inject", "pycowsay", PKG["black"]["spec"]])
    assert not run_pipx_cli(["pin", "pycowsay", "--injected-only"])

    assert not run_pipx_cli(["reinstall", "--python", sys.executable, "pycowsay"])

    assert PipxMetadata(CTX.venvs / "pycowsay").injected_packages["black"].pinned


@pytest.mark.usefixtures("pipx_temp_env")
def test_reinstall_keeps_the_version_of_a_pinned_injection(tmp_path: Path) -> None:
    write_wheel(tmp_path, "plugin", "1.0")
    app: Final[Path] = write_wheel(tmp_path, "mytool", "1.0")
    pip_args: Final[str] = f'--pip-args=--no-index --find-links="{tmp_path}"'
    assert not run_pipx_cli(["install", "--backend", "pip", str(app)])
    assert not run_pipx_cli(["inject", "mytool", "plugin>=1", pip_args])
    assert not run_pipx_cli(["pin", "mytool", "--injected-only"])
    write_wheel(tmp_path, "plugin", "2.0")
    write_wheel(tmp_path, "plugin", "1.0+local")

    assert not run_pipx_cli(["reinstall", "--python", sys.executable, "mytool"])

    pinned: Final[PackageInfo] = PipxMetadata(CTX.venvs / "mytool").injected_packages["plugin"]
    assert (pinned.pinned, pinned.package_version, pinned.package_or_url, pinned.pip_args) == (
        True,
        "1.0",
        "plugin>=1",
        ["--no-index", f"--find-links={tmp_path.resolve()}"],
    )


@pytest.mark.usefixtures("pipx_temp_env")
def test_reinstall_keeps_previous_environment_when_a_pin_conflicts(tmp_path: Path, package_cache_dir: Path) -> None:
    for wheel in package_cache_dir.glob("pip-*.whl"):
        shutil.copy(wheel, tmp_path)
    write_wheel(tmp_path, "plugin", "1.0")
    write_wheel(tmp_path, "mytool", "1.0", requires=("plugin>=1",))
    pip_args: Final[str] = f'--pip-args=--no-index --find-links="{tmp_path}"'
    assert not run_pipx_cli(["install", "--backend", "pip", "--include-deps", "mytool>=1", pip_args])
    assert not run_pipx_cli(["inject", "mytool", "plugin>=1", "--force", pip_args])
    assert not run_pipx_cli(["pin", "mytool", "--injected-only"])
    write_wheel(tmp_path, "plugin", "2.0")
    write_wheel(tmp_path, "helper", "1.0")
    write_wheel(tmp_path, "mytool", "2.0", requires=("plugin>=2", "helper"))

    assert run_pipx_cli(["reinstall", "--python", sys.executable, "mytool"])

    metadata: Final[PipxMetadata] = PipxMetadata(CTX.venvs / "mytool")
    helper: Final[Path] = CTX.bin_dir / app_name("helper")
    assert (
        metadata.main_package.package_version,
        metadata.injected_packages["plugin"].package_version,
        helper.exists(),
        helper.is_symlink(),
    ) == ("1.0", "1.0", False, False)


@pytest.mark.usefixtures("pipx_temp_env")
def test_reinstall_all_quiet_says_nothing(capsys: pytest.CaptureFixture[str]) -> None:
    assert not run_pipx_cli(["install", "pycowsay"])
    capsys.readouterr()

    assert not run_pipx_cli(["reinstall-all", "--python", sys.executable, "--quiet"])

    captured = capsys.readouterr()
    assert (captured.out, captured.err) == ("", "")


@pytest.mark.usefixtures("pipx_temp_env")
def test_reinstall_all_json_reports_the_environments(capsys: pytest.CaptureFixture[str]) -> None:
    assert not run_pipx_cli(["install", "pycowsay"])
    capsys.readouterr()

    assert not run_pipx_cli(["reinstall-all", "--python", sys.executable, "--output", "json"])

    assert json.loads(capsys.readouterr().out) == {
        "command": ["reinstall-all"],
        "data": {"environments": [{"environment": "pycowsay"}]},
        "pipx_result_version": "1",
        "errors": [],
        "exit_code": 0,
        "status": "success",
    }


@pytest.mark.usefixtures("pipx_temp_env")
def test_reinstall_json_reports_a_missing_environment(capsys: pytest.CaptureFixture[str]) -> None:
    assert run_pipx_cli(["reinstall", "--python", sys.executable, "--output", "json", "missing"])

    assert json.loads(capsys.readouterr().out)["status"] == "error"


@pytest.mark.parametrize(
    ("suffixes", "status", "environments"),
    [
        pytest.param([], "error", [], id="error"),
        pytest.param(["-other"], "partial", [{"environment": "pycowsay-other"}], id="partial"),
    ],
)
@pytest.mark.usefixtures("pipx_temp_env")
def test_reinstall_all_json_reports_returned_errors(
    capsys: pytest.CaptureFixture[str], suffixes: list[str], status: str, environments: list[dict[str, str]]
) -> None:
    assert not run_pipx_cli(["install", "pycowsay"])
    for suffix in suffixes:
        assert not run_pipx_cli(["install", "pycowsay", f"--suffix={suffix}"])
    python: Final[Path] = get_venv_paths(CTX.venvs / "pycowsay")[1]
    capsys.readouterr()

    assert run_pipx_cli(["reinstall-all", "--python", str(python), "--output", "json"]) == 1

    result = json.loads(capsys.readouterr().out)
    assert (
        result["status"],
        result["data"]["environments"],
        [(error["environment"], error["code"]) for error in result["errors"]],
        "the python executable would be deleted" in result["errors"][0]["message"],
        python.is_file(),
    ) == (status, environments, [("pycowsay", "environment_reinstall_failed")], True, True)


@pytest.mark.usefixtures("pipx_temp_env")
def test_reinstall_all_json_reports_no_environments(capsys: pytest.CaptureFixture[str]) -> None:
    assert not run_pipx_cli(["reinstall-all", "--python", sys.executable, "--output", "json"])

    assert json.loads(capsys.readouterr().out)["data"] == {"environments": []}


@pytest.mark.parametrize(
    ("argv", "command"),
    [
        pytest.param(["reinstall", "pycowsay"], "reinstall", id="reinstall"),
        pytest.param(["reinstall-all"], "reinstall-all", id="reinstall-all"),
    ],
)
def test_reinstall_json_with_injected_package_prints_only_the_envelope(
    installed_with_injection: pytest.CaptureFixture[str],
    argv: list[str],
    command: str,
) -> None:
    assert not run_pipx_cli([*argv, "--python", sys.executable, "--output", "json"])

    assert json.loads(installed_with_injection.readouterr().out) == {
        "command": [command],
        "data": {"environments": [{"environment": "pycowsay"}]},
        "pipx_result_version": "1",
        "errors": [],
        "exit_code": 0,
        "status": "success",
    }


@pytest.fixture
def installed_with_injection(
    pipx_temp_env: None,  # ruff:ignore[unused-function-argument]  # requested for its isolated pipx home
    capsys: pytest.CaptureFixture[str],
) -> pytest.CaptureFixture[str]:
    assert not run_pipx_cli(["install", "pycowsay"])
    assert not run_pipx_cli(["inject", "pycowsay", PKG["black"]["spec"]])
    capsys.readouterr()
    return capsys


def test_reinstall_reports_the_reinjected_package(installed_with_injection: pytest.CaptureFixture[str]) -> None:
    assert not run_pipx_cli(["reinstall", "--python", sys.executable, "pycowsay"])

    assert "injected package black into venv pycowsay" in installed_with_injection.readouterr().out


@pytest.mark.usefixtures("pipx_temp_env")
@pytest.mark.parametrize(
    "pip_args",
    [pytest.param("--no-cache-dir", id="option"), pytest.param("--no-cache-dir --", id="trailing-separator")],
)
@pytest.mark.parametrize(
    "specifier", [pytest.param(str, id="path"), pytest.param(lambda project: project.as_uri(), id="file-url")]
)
def test_reinstall_preserves_short_editable_option_with_overrides(
    empty_project: Path, pip_args: str, specifier: Callable[[Path], str]
) -> None:
    assert not run_pipx_cli(["install", "--pip-args=-e", specifier(empty_project)])
    installed = CTX.venvs / "empty-project"
    (marker := installed / "pipx_unfinished_v2").touch()

    assert not run_pipx_cli(["upgrade-all", f"--pip-args={pip_args}"])

    direct_url: Final[Path] = next(installed.glob("**/empty_project-*.dist-info/direct_url.json"))
    assert (marker.exists(), json.loads(direct_url.read_text(encoding="utf-8"))["dir_info"]["editable"]) == (
        False,
        True,
    )


@pytest.mark.usefixtures("pipx_temp_env")
def test_reinstall_records_injected_local_project_under_its_new_name(
    empty_project_wheel: Path, local_extras_project: Path
) -> None:
    assert not run_pipx_cli(["install", "--backend", "pip", str(empty_project_wheel)])
    assert not run_pipx_cli(["inject", "--include-apps", "empty-project", str(local_extras_project)])
    pyproject: Final[Path] = local_extras_project / "pyproject.toml"
    renamed: Final[str] = pyproject.read_text(encoding="utf-8").replace('name = "repeatme"', 'name = "renamed"')
    pyproject.write_text(f'{renamed}[tool.flit.module]\nname = "repeatme"\n', encoding="utf-8")

    assert not run_pipx_cli(["reinstall", "empty-project"])

    assert list(PipxMetadata(CTX.venvs / "empty-project").injected_packages) == ["renamed"]


@pytest.mark.usefixtures("pipx_temp_env")
def test_reinstall_keeps_main_package_a_plugin_depends_on(tmp_path: Path) -> None:
    plugin_index: Final[Path] = tmp_path / "plugin-index"
    write_wheel(plugin_index, "plugin", "1.0", requires=("tool",))
    write_wheel(plugin_index, "tool", "99.0")
    assert not run_pipx_cli(["install", "--backend", "pip", str(write_wheel(tmp_path / "local", "tool", "1.0"))])
    assert not run_pipx_cli(["inject", "tool", "plugin", f"--pip-args=--no-index --find-links={plugin_index}"])

    assert not run_pipx_cli(["reinstall", "--python", sys.executable, "tool"])

    assert module_version("tool") == "1.0"


@SKIP_IF_WINDOWS
@pytest.mark.usefixtures("pipx_temp_env", "signal_handlers")
def test_reinstall_restores_venv_on_sigterm_to_pipx_alone(
    capsys: pytest.CaptureFixture[str], before_venv_subprocess: Callable[[Path, Callable[[], None]], None]
) -> None:
    assert not run_pipx_cli(["install", "pycowsay"])
    capsys.readouterr()
    metadata_before: Final[str] = (CTX.venvs / "pycowsay" / PIPX_INFO_FILENAME).read_text()
    before_venv_subprocess(CTX.venvs / "pycowsay", lambda: os.kill(os.getpid(), signal.SIGTERM))

    exit_code: Final[int] = run_pipx_cli(["reinstall", "--python", sys.executable, "pycowsay"])

    assert (exit_code, (CTX.venvs / "pycowsay" / PIPX_INFO_FILENAME).read_text()) == (1, metadata_before)


@SKIP_IF_WINDOWS
@pytest.mark.usefixtures("pipx_temp_env", "signal_handlers")
def test_reinstall_finishes_the_restore_through_a_second_signal(
    mocker: MockerFixture, before_venv_subprocess: Callable[[Path, Callable[[], None]], None]
) -> None:
    assert not run_pipx_cli(["install", "pycowsay"])
    metadata_before: Final[str] = (record := CTX.venvs / "pycowsay" / PIPX_INFO_FILENAME).read_text()
    before_venv_subprocess(CTX.venvs / "pycowsay", lambda: os.kill(os.getpid(), signal.SIGTERM))
    interrupted: Final[list[Path]] = []

    def rmdir_then_interrupt(path: Path, *, safe_rm: bool = True) -> None:
        rmdir(path, safe_rm=safe_rm)
        if path == record.parent:
            interrupted.append(path)
            signal.raise_signal(signal.SIGINT)

    mocker.patch.object(transaction, "rmdir", autospec=True, side_effect=rmdir_then_interrupt)

    run_pipx_cli(["reinstall", "--python", sys.executable, "pycowsay"])

    assert (interrupted, record.read_text()) == ([record.parent], metadata_before)


@pytest.mark.usefixtures("pipx_temp_env")
def test_reinstall_injected_package_without_source_hides_url_credentials(capsys: pytest.CaptureFixture[str]) -> None:
    assert not run_pipx_cli(["install", "pycowsay"])
    metadata: Final[PipxMetadata] = PipxMetadata(CTX.venvs / "pycowsay")
    index: Final[str] = "--index-url=https://u:s3cr3ttok@host/simple"
    metadata.injected_packages["helper"] = replace(
        metadata.main_package, package="helper", package_or_url=None, pip_args=[index]
    )
    metadata.write()
    capsys.readouterr()

    assert run_pipx_cli(["reinstall", "pycowsay"])

    err: Final[str] = " ".join(capsys.readouterr().err.split())
    assert (redact_url_credentials(index) in err, "s3cr3ttok" in err) == (True, False)


@pytest.mark.usefixtures("pipx_temp_env")
def test_reinstall_leaves_the_venv_in_place_if_backup_cannot_start(mocker: MockerFixture) -> None:
    assert not run_pipx_cli(["install", "pycowsay"])
    record: Final[Path] = CTX.venvs / "pycowsay" / PIPX_INFO_FILENAME
    metadata_before: Final[str] = record.read_text()
    mocker.patch.object(Path, "rename", autospec=True, side_effect=OSError(errno.EBUSY, "backup is busy"))

    with pytest.raises(OSError, match="backup is busy"):
        run_pipx_cli(["reinstall", "--python", sys.executable, "pycowsay"])

    assert (record.read_text(), list(CTX.trash.iterdir())) == (metadata_before, [])


@pytest.mark.usefixtures("pipx_temp_env")
def test_reinstall_backup_moves_across_filesystems(mocker: MockerFixture) -> None:
    assert not run_pipx_cli(["install", "pycowsay"])
    venv_dir: Final[Path] = CTX.venvs / "pycowsay"
    version: Final[str | None] = PipxMetadata(venv_dir).main_package.package_version
    parked: Final[list[Path]] = []
    real_rename = Path.rename

    def rename(source: Path, target: Path) -> Path:
        if source.is_relative_to(CTX.trash) != target.is_relative_to(CTX.trash):
            raise OSError(errno.EXDEV, "Invalid cross-device link")
        moved: Final[Path] = real_rename(source, target)
        if source == venv_dir:
            parked.append(source)
        return moved

    mocker.patch.object(Path, "rename", autospec=True, side_effect=rename)

    assert not run_pipx_cli(["reinstall", "--python", sys.executable, "pycowsay"])

    assert (PipxMetadata(venv_dir).main_package.package_version, parked, list(CTX.trash.iterdir())) == (
        version,
        [venv_dir],
        [],
    )


@SKIP_IF_WINDOWS
@pytest.mark.usefixtures("pipx_temp_env", "signal_handlers")
def test_reinstall_restores_after_an_interrupt_while_the_old_venv_moves(mocker: MockerFixture) -> None:
    assert not run_pipx_cli(["install", "pycowsay"])
    venv_dir: Final[Path] = CTX.venvs / "pycowsay"
    record: Final[Path] = venv_dir / PIPX_INFO_FILENAME
    metadata_before: Final[str] = record.read_text()
    real_rename = Path.rename
    interrupted: Final[list[Path]] = []

    def rename(source: Path, target: Path) -> Path:
        if source.is_relative_to(CTX.trash) != target.is_relative_to(CTX.trash):
            raise OSError(errno.EXDEV, "Invalid cross-device link")
        moved: Final[Path] = real_rename(source, target)
        if source == venv_dir:
            interrupted.append(source)
            signal.raise_signal(signal.SIGINT)
        return moved

    mocker.patch.object(Path, "rename", autospec=True, side_effect=rename)

    assert (
        run_pipx_cli(["reinstall", "--python", sys.executable, "pycowsay"]),
        record.read_text(),
        interrupted,
        list(CTX.trash.iterdir()),
    ) == (1, metadata_before, [venv_dir], [])


@pytest.mark.parametrize(
    ("phase", "recovery_command"),
    [
        pytest.param("injected", ("reinstall", "pycowsay"), id="during-reinject"),
        pytest.param("main", ("reinstall", "pycowsay"), id="during-main"),
        pytest.param("backup", ("reinstall", "pycowsay"), id="before-environment-exists"),
        pytest.param("backup", ("reinstall-all",), id="reinstall-all-recovers-missing"),
        pytest.param("backup", ("upgrade", "pycowsay"), id="upgrade-recovers-missing"),
        pytest.param("backup", ("install", "pycowsay"), id="install-recovers-missing"),
    ],
)
def test_reinstall_recovers_injected_packages_after_killed_reinstall(
    venv_with_pinned_injection: Path,
    pipx_session_shared_dir: Path,
    root: Path,
    tmp_path: Path,
    *,
    phase: str,
    recovery_command: tuple[str, ...],
) -> None:
    recorded: Final[dict[str, tuple[str | None, list[str], bool]]] = {
        name: (package.package_or_url, package.pip_args, package.pinned)
        for name, package in PipxMetadata(venv_with_pinned_injection).injected_packages.items()
    }

    child_script: Final[str] = (
        "import os, sys\n"
        "from pathlib import Path\n"
        "from pipx import paths\n"
        "paths.OVERRIDE_PIPX_SHARED_LIBS = Path(os.environ['PIPX_TEST_SHARED_LIBS'])\n"
        "paths.OVERRIDE_PIPX_GLOBAL_SHARED_LIBS = Path(os.environ['PIPX_TEST_SHARED_LIBS'])\n"
        "paths.CTX.make_local()\n"
        "from pipx import main, venv as venv_module\n"
        "from pipx.commands import reinstall\n"
        "phase = os.environ['PIPX_TEST_REINSTALL_PHASE']\n"
        "create_backup = reinstall._create_reinstall_backup\n"
        "def kill_after_backup(venv_dir):\n"
        "    backup = create_backup(venv_dir)\n"
        "    if phase == 'backup':\n"
        "        os._exit(1)\n"
        "    return backup\n"
        "reinstall._create_reinstall_backup = kill_after_backup\n"
        "real_install = venv_module.Venv.install_package\n"
        "def kill_in_install(self, package_name, *args, **kwargs):\n"
        "    step = 'main' if kwargs.get('is_main_package', False) else 'injected'\n"
        "    if step == phase:\n"
        "        os._exit(1)\n"
        "    return real_install(self, package_name, *args, **kwargs)\n"
        "venv_module.Venv.install_package = kill_in_install\n"
        "sys.argv = ['pipx', 'reinstall', 'pycowsay']\n"
        "main.cli()\n"
    )
    child_env: Final[dict[str, str]] = {
        **os.environ,
        "PIPX_HOME": str(CTX.home),
        "PIPX_BIN_DIR": str(CTX.bin_dir),
        "PIPX_MAN_DIR": str(CTX.man_dir),
        "PIPX_COMPLETION_DIR": str(CTX.completion_dir),
        "PIPX_DEFAULT_PYTHON": sys.executable,
        "PIPX_TEST_SHARED_LIBS": str(pipx_session_shared_dir),
        "PIPX_TEST_REINSTALL_PHASE": phase,
        "PYTHONPATH": str(root / "src"),
    }
    error_log: Final[Path] = tmp_path / "interrupted-reinstall.log"
    with error_log.open("wb") as stderr:
        killed: Final[subprocess.CompletedProcess[bytes]] = subprocess.run(
            [sys.executable, "-c", child_script], env=child_env, check=False, stdout=subprocess.DEVNULL, stderr=stderr
        )
    assert killed.returncode == 1, error_log.read_text(encoding="utf-8", errors="replace")

    assert run_pipx_cli(["list"]) == 1
    assert not run_pipx_cli(list(recovery_command))

    recovered: Final[dict[str, tuple[str | None, list[str], bool]]] = {
        name: (package.package_or_url, package.pip_args, package.pinned)
        for name, package in PipxMetadata(venv_with_pinned_injection).injected_packages.items()
    }
    assert (recovered, list(CTX.trash.iterdir())) == (recorded, [])


@pytest.fixture
def venv_with_pinned_injection(installed_pycowsay: Path) -> Path:
    # Keep the initial installs outside the recovery timeout on slow Windows runners.
    pip_args: Final[str] = f"--pip-args=--index-url={os.environ['PIP_INDEX_URL']}"
    assert not run_pipx_cli(["inject", installed_pycowsay.name, PKG["black"]["spec"], pip_args])
    assert not run_pipx_cli(["pin", "--injected-only", installed_pycowsay.name])
    return installed_pycowsay


@pytest.fixture(
    params=[
        pytest.param(("after-exposure", True), id="after-exposure"),
        pytest.param(
            ("during-copy", False), id="during-copy", marks=pytest.mark.skipif(os.name != "nt", reason="Windows copies")
        ),
        pytest.param(("before-exposure", False), id="before-exposure", marks=SKIP_IF_WINDOWS),
    ]
)
def interrupted_publication(
    *,
    request: pytest.FixtureRequest,
    two_app_project: Path,
    pipx_session_shared_dir: Path,
    root: Path,
    tmp_path: Path,
    pipx_temp_env: None,  # ruff:ignore[unused-function-argument]  # activate the temporary home before installing
) -> _InterruptedPublication:
    stage, new_launcher_expected = request.param
    assert not run_pipx_cli(["install", str(two_app_project)])
    old_launcher: Final[Path] = CTX.bin_dir / app_name("empty-project-extra")
    new_launcher: Final[Path] = CTX.bin_dir / app_name("empty-project-added")
    if stage == "before-exposure":
        new_launcher.symlink_to(tmp_path / "missing-original")
    project: Final[Path] = two_app_project / "pyproject.toml"
    project.write_text(
        project.read_text(encoding="utf-8").replace("empty-project-extra", "empty-project-added"), encoding="utf-8"
    )
    log: Final[Path] = tmp_path / "interrupted-publication.log"
    with log.open("wb") as stderr:
        interrupted: Final[subprocess.CompletedProcess[bytes]] = subprocess.run(
            [
                sys.executable,
                "-c",
                (
                    "import os, sys\n"
                    "from pathlib import Path\n"
                    "from pipx.commands import common\n"
                    "from pipx.paths import CTX\n"
                    "if os.name == 'nt': common._CAN_SYMLINK_CACHE[CTX.bin_dir] = False\n"
                    "publish = common.expose_resources_globally\n"
                    "def publish_then_exit(*args, **kwargs):\n"
                    "    publish(*args, **kwargs)\n"
                    "    os._exit(71)\n"
                    "def copy_then_exit(source, destination):\n"
                    "    Path(destination).write_bytes(b'partial copy')\n"
                    "    os._exit(71)\n"
                    "stage = os.environ['PIPX_TEST_PUBLICATION_STAGE']\n"
                    "if stage == 'before-exposure':\n"
                    "    common.expose_resources_globally = lambda *args, **kwargs: os._exit(71)\n"
                    "elif stage == 'during-copy':\n"
                    "    common.shutil.copy = copy_then_exit\n"
                    "else:\n"
                    "    common.expose_resources_globally = publish_then_exit\n"
                    "from pipx import main\n"
                    "sys.argv = ['pipx', 'reinstall', 'empty-project']\n"
                    "main.cli()\n"
                ),
            ],
            env={
                **os.environ,
                "PIPX_HOME": str(CTX.home),
                "PIPX_BIN_DIR": str(CTX.bin_dir),
                "PIPX_MAN_DIR": str(CTX.man_dir),
                "PIPX_COMPLETION_DIR": str(CTX.completion_dir),
                "PIPX_DEFAULT_PYTHON": sys.executable,
                "PIPX_SHARED_LIBS": str(pipx_session_shared_dir),
                "PIPX_TEST_PUBLICATION_STAGE": stage,
                "PYTHONPATH": str(root / "src"),
            },
            check=False,
            stderr=stderr,
        )
    assert interrupted.returncode == 71, log.read_text(encoding="utf-8", errors="replace")
    assert file_or_symlink(old_launcher)
    assert new_launcher.is_file() == new_launcher_expected
    assert (CTX.bin_dir / app_name("empty-project")).read_bytes() != b"partial copy"
    return _InterruptedPublication(project=two_app_project, old_launcher=old_launcher, new_launcher=new_launcher)


@dataclass(frozen=True, slots=True, kw_only=True)
class _InterruptedPublication:
    project: Path
    old_launcher: Path
    new_launcher: Path


def test_reinstall_finishes_publication_after_interruption(interrupted_publication: _InterruptedPublication) -> None:
    planned = transaction.reinstall_metadata(CTX.venvs / "empty-project").main_package.resources.apps
    assert set(planned) == {app_name("empty-project"), interrupted_publication.new_launcher.name}
    assert not run_pipx_cli(["install", str(interrupted_publication.project)])

    assert (
        file_or_symlink(interrupted_publication.old_launcher),
        interrupted_publication.new_launcher.is_file(),
        list(CTX.trash.iterdir()),
    ) == (False, True, [])


@pytest.mark.parametrize(
    "interrupted_publication", [pytest.param(("before-exposure", False), id="before-exposure")], indirect=True
)
@SKIP_IF_WINDOWS
def test_reinstall_recovery_preserves_link_changed_after_interruption(
    interrupted_publication: _InterruptedPublication, tmp_path: Path
) -> None:
    launcher: Final[Path] = interrupted_publication.new_launcher
    replacement: Final[Path] = tmp_path / "missing-replacement"
    launcher.unlink()
    launcher.symlink_to(replacement)

    assert not run_pipx_cli(["install", str(interrupted_publication.project)])

    assert (launcher.readlink(), list(CTX.trash.iterdir())) == (replacement, [])


@pytest.mark.parametrize(
    "interrupted_publication", [pytest.param(("after-exposure", True), id="after-exposure")], indirect=True
)
@pytest.mark.parametrize(
    ("field", "value"),
    [
        pytest.param("packages", ["removed-plugin"], id="absent-package"),
        pytest.param("replacements", [], id="malformed-replacements"),
    ],
)
def test_reinstall_keeps_backup_for_an_invalid_publication_plan(
    interrupted_publication: _InterruptedPublication, field: str, value: list[str], capsys: pytest.CaptureFixture[str]
) -> None:
    (backup,) = CTX.trash.glob("*-pipx-recovery")
    record: Final[Path] = transaction.reinstall_publication_path(backup)
    plan = json.loads(record.read_text(encoding="utf-8"))
    plan[field] = value
    record.write_text(json.dumps(plan), encoding="utf-8")

    assert run_pipx_cli(["pin", "empty-project"]) == 1

    error: Final[str] = " ".join(capsys.readouterr().err.split())
    assert ("Could not finish publishing empty-project." in error, backup.is_dir()) == (True, True)
    assert file_or_symlink(interrupted_publication.old_launcher)


def test_reinstall_publication_stays_pending_if_its_bin_directory_changed(
    interrupted_publication: _InterruptedPublication,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    monkeypatch.setattr(paths, "OVERRIDE_PIPX_BIN_DIR", tmp_path / "new-bin-dir")
    CTX.make_local()

    assert run_pipx_cli(["install", str(interrupted_publication.project)]) == 1

    assert "exposure directories changed" in " ".join(capsys.readouterr().err.split())
    assert file_or_symlink(interrupted_publication.old_launcher)
    assert list(CTX.trash.glob("*-pipx-recovery"))


@pytest.mark.usefixtures("pipx_temp_env")
def test_pin_restores_pending_reinstall_before_writing_metadata() -> None:
    assert not run_pipx_cli(["install", "pycowsay"])
    venv_dir: Final[Path] = CTX.venvs / "pycowsay"
    (marker := venv_dir / "original-only").touch()
    CTX.trash.mkdir(exist_ok=True)
    backup: Final[Path] = CTX.trash / "pycowsay-d9fca04d-pipx-recovery"
    shutil.copytree(venv_dir, backup, symlinks=True)
    marker.unlink()

    assert not run_pipx_cli(["pin", "pycowsay"])

    assert (PipxMetadata(venv_dir).main_package.pinned, marker.is_file(), backup.exists()) == (True, True, False)


@pytest.mark.usefixtures("pipx_temp_env")
def test_upgrade_all_after_recovering_a_missing_environment(
    tmp_path: Path, package_cache_dir: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    write_wheel(tmp_path, "recovery_demo", "1.0")
    assert not run_pipx_cli([
        "install",
        f"--pip-args=--no-index --find-links='{tmp_path}' --find-links='{package_cache_dir}'",
        "recovery-demo",
    ])
    venv_dir: Final[Path] = CTX.venvs / "recovery-demo"
    CTX.trash.mkdir(exist_ok=True)
    backup: Final[Path] = venv_dir.rename(CTX.trash / "recovery-demo-d9fca04d-pipx-recovery")
    write_wheel(tmp_path, "recovery_demo", "2.0")
    capsys.readouterr()

    assert run_pipx_cli(["list", "recovery-demo", "--outdated"]) == 1
    assert "Reinstall was interrupted" in capsys.readouterr().err
    assert not run_pipx_cli(["upgrade-all"])

    metadata: Final[PackageInfo] = PipxMetadata(venv_dir).main_package
    assert (metadata.package_version, backup.exists()) == ("2.0", False)


@pytest.mark.parametrize(
    "command", [pytest.param(("uninstall", "pycowsay"), id="one"), pytest.param(("uninstall-all",), id="all")]
)
@pytest.mark.usefixtures("pipx_temp_env")
def test_uninstall_consumes_a_pending_reinstall_backup(command: tuple[str, ...]) -> None:
    assert not run_pipx_cli(["install", "pycowsay"])
    venv_dir: Final[Path] = CTX.venvs / "pycowsay"
    CTX.trash.mkdir(exist_ok=True)
    backup: Final[Path] = venv_dir.rename(CTX.trash / "pycowsay-d9fca04d-pipx-recovery")

    assert not run_pipx_cli(list(command))
    assert not run_pipx_cli(["reinstall-all"])

    assert (venv_dir.exists(), backup.exists(), (CTX.bin_dir / app_name("pycowsay")).exists()) == (False, False, False)
