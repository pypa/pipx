from __future__ import annotations

import json
import os
import shutil
import sys
from pathlib import Path
from subprocess import CompletedProcess
from typing import TYPE_CHECKING, Final, TypeAlias

import pytest
from flit_core.wheel import make_wheel_in
from packaging.specifiers import SpecifierSet

from harness import app_name, run_pipx_cli, write_wheel
from pipx import main, standalone_python
from pipx.constants import MINIMUM_PYTHON_VERSION, FetchPythonOptions
from pipx.interpreter import InterpreterResolutionError
from pipx.package_specifier import find_links_locations
from pipx.paths import CTX
from pipx.pipx_metadata_file import PipxMetadata
from pipx.requires_python import (
    interpreter_for,
    rejected_constraint,
    unsatisfied_by_interpreter,
    unsatisfied_constraint,
)
from pipx.util import PipxError
from pipx.venv import Venv

if TYPE_CHECKING:
    from collections.abc import Callable

    from pytest_mock import MockerFixture, MockType

    _FakeInterpreters: TypeAlias = Callable[[dict[str, str], dict[str, str]], None]

_REQUIRES_UV: Final[pytest.MarkDecorator] = pytest.mark.skipif(
    shutil.which("uv") is None, reason="uv binary not on PATH"
)


@pytest.mark.parametrize(
    ("output", "expected"),
    [
        pytest.param(
            "ERROR: Package 'oldpkg' requires a different Python: 3.14.6 not in '<3.12'",
            SpecifierSet("<3.12"),
            id="rejection",
        ),
        pytest.param(
            "ERROR: Package 'x' requires a different Python: 3.14.6 not in '>=3.9,<3.12'",
            SpecifierSet("<3.12,>=3.9"),
            id="two-clauses",
        ),
        pytest.param(
            "  cause: Because the current Python version (3.11.17) does not satisfy Python>=3.12 and x==1 depends on",
            SpecifierSet(">=3.12"),
            id="uv-rejection",
        ),
        pytest.param(
            "  cause: Because the current Python version (3.11.17) does not satisfy\n         Python>=3.12,<3.16, we",
            SpecifierSet("<3.16,>=3.12"),
            id="uv-wrapped-two-clauses",
        ),
        pytest.param(
            "  cause: Because the current Python version (3.11.17) does not satisfy all of:\n"
            "             Python>=3.12,<3.15\n             Python>=3.16\n         and x==0.1 depends on one of:",
            SpecifierSet("<3.15,>=3.12"),
            id="uv-union",
        ),
        pytest.param(
            "  cause: Because the current Python version (3.11.17) does not satisfy all of:\n"
            "             Python>=3.12,<3.13\n             Python>=3.14\n         and x==0.1 depends on one of:",
            SpecifierSet(">=3.14"),
            id="uv-union-newest-range",
        ),
        pytest.param(
            "  cause: Because the current Python version (3.11.17) does not satisfy all of:\n"
            "             Python>=3.20,<3.21\n             Python>=3.22\n",
            SpecifierSet("<3.21,>=3.20"),
            id="uv-union-beyond-pipx",
        ),
        pytest.param("ERROR: No matching distribution found for oldpkg", None, id="other-error"),
        pytest.param("", None, id="empty"),
    ],
)
def test_rejected_constraint_reads_the_backend_complaint(output: str, expected: SpecifierSet | None) -> None:
    assert rejected_constraint(output) == expected


@pytest.mark.parametrize(
    ("requires_python", "python_version", "expected"),
    [
        pytest.param("<3.12", "3.14.6", SpecifierSet("<3.12"), id="violated"),
        pytest.param("<3.12", "3.11.9", None, id="satisfied"),
        pytest.param(None, "3.14.6", None, id="undeclared"),
        pytest.param("", "3.14.6", None, id="empty"),
        pytest.param("not-a-specifier", "3.14.6", None, id="unreadable"),
    ],
)
def test_unsatisfied_constraint_reports_only_a_mismatch(
    requires_python: str | None,
    python_version: str,
    expected: SpecifierSet | None,
) -> None:
    assert unsatisfied_constraint(requires_python, python_version) == expected


def test_python_version_probe_skips_import_settings(mocker: MockerFixture) -> None:
    mocker.patch("pipx.requires_python.which_on_path", autospec=True, return_value=sys.executable)
    probe: Final[MockType] = mocker.patch(
        "pipx.requires_python.run_subprocess", autospec=True, return_value=CompletedProcess([], 0, stdout="3.14.0\n")
    )

    assert unsatisfied_by_interpreter("<3.14", "python") == SpecifierSet("<3.14")

    assert probe.call_args.args[0][:4] == [sys.executable, "-I", "-S", "-c"]
    assert probe.call_args.kwargs["run_dir"] == Path(sys.executable).anchor


def test_python_version_probe_anchors_relative_path(
    mocker: MockerFixture, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    monkeypatch.chdir(tmp_path)
    probe: Final[MockType] = mocker.patch(
        "pipx.requires_python.run_subprocess", autospec=True, return_value=CompletedProcess([], 0, stdout="3.14.0\n")
    )

    assert unsatisfied_by_interpreter(">=3.14", str(Path("bin") / "python")) is None

    assert probe.call_args.args[0][0] == str(Path.cwd() / "bin" / "python")


def test_python_version_probe_ignores_a_command_missing_from_path(mocker: MockerFixture) -> None:
    mocker.patch("pipx.requires_python.which_on_path", autospec=True, return_value=None)
    probe: Final[MockType] = mocker.patch("pipx.requires_python.run_subprocess", autospec=True)

    assert unsatisfied_by_interpreter(">=3.14", "python-missing") is None

    probe.assert_not_called()


def test_interpreter_for_takes_the_newest_installed_match(fake_interpreters: _FakeInterpreters, tmp_path: Path) -> None:
    fake_interpreters({"3.11": "3.11.9", "3.10": "3.10.14"}, {})

    assert interpreter_for(SpecifierSet("<3.12"), FetchPythonOptions.NEVER) == str(tmp_path / "py" / "3.11.9")


@pytest.fixture
def fake_interpreters(mocker: MockerFixture, tmp_path: Path) -> _FakeInterpreters:
    # minor X.Y resolves to the installed full version; a missing minor downloads the fetched one when allowed
    def install(installed: dict[str, str], fetched: dict[str, str]) -> None:
        def resolve(minor: str, fetch: FetchPythonOptions) -> str:
            if minor in installed:
                return str(tmp_path / "py" / installed[minor])
            if fetch is FetchPythonOptions.MISSING and minor in fetched:
                return str(tmp_path / "downloaded" / fetched[minor])
            raise InterpreterResolutionError(source="the system", version=minor)

        mocker.patch("pipx.requires_python.find_python_interpreter", side_effect=resolve, autospec=True)
        mocker.patch(
            "pipx.requires_python.run_subprocess",
            side_effect=lambda cmd, **_: CompletedProcess(cmd, 0, stdout=f"{Path(cmd[0]).name}\n"),
            autospec=True,
        )

    return install


def test_interpreter_for_skips_a_version_the_system_lacks(fake_interpreters: _FakeInterpreters, tmp_path: Path) -> None:
    fake_interpreters({"3.11": "3.11.9"}, {})

    assert interpreter_for(SpecifierSet("<3.13"), FetchPythonOptions.NEVER) == str(tmp_path / "py" / "3.11.9")


def test_interpreter_for_accepts_a_patch_above_a_lower_bound(
    fake_interpreters: _FakeInterpreters, tmp_path: Path
) -> None:
    fake_interpreters({"3.13": "3.13.7"}, {})

    assert interpreter_for(SpecifierSet(">=3.13.5,<3.14"), FetchPythonOptions.NEVER) == str(tmp_path / "py" / "3.13.7")


def test_interpreter_for_rejects_a_patch_above_an_upper_bound(
    fake_interpreters: _FakeInterpreters, tmp_path: Path
) -> None:
    fake_interpreters({"3.14": "3.14.6", "3.13": "3.13.7"}, {})

    assert interpreter_for(SpecifierSet("<3.14.1"), FetchPythonOptions.NEVER) == str(tmp_path / "py" / "3.13.7")


def test_interpreter_for_rejects_every_patch_below_a_lower_bound(
    fake_interpreters: _FakeInterpreters,
) -> None:
    fake_interpreters({"3.13": "3.13.2"}, {})

    with pytest.raises(PipxError, match="--fetch-python=missing"):
        interpreter_for(SpecifierSet(">=3.13.5,<3.14"), FetchPythonOptions.NEVER)


def test_interpreter_for_fetches_when_the_caller_allows_it(
    fake_interpreters: _FakeInterpreters, tmp_path: Path
) -> None:
    fake_interpreters({}, {"3.11": "3.11.9"})

    assert interpreter_for(SpecifierSet("==3.11.*"), FetchPythonOptions.MISSING) == str(
        tmp_path / "downloaded" / "3.11.9"
    )


def test_interpreter_for_reports_a_system_without_a_match(
    fake_interpreters: _FakeInterpreters,
) -> None:
    fake_interpreters({}, {})

    with pytest.raises(PipxError, match="--fetch-python=missing"):
        interpreter_for(SpecifierSet("==3.11.*"), FetchPythonOptions.NEVER)


def test_interpreter_for_reports_a_constraint_no_release_meets() -> None:
    with pytest.raises(PipxError, match="No Python that pipx supports satisfies"):
        interpreter_for(SpecifierSet("<3.5"), FetchPythonOptions.NEVER)


@pytest.mark.parametrize(
    "backend",
    [
        pytest.param("pip", id="pip"),
        pytest.param("uv", id="uv", marks=_REQUIRES_UV),
    ],
)
@pytest.mark.usefixtures("pipx_temp_env", "older_python", "capsys")
def test_install_moves_to_a_python_the_package_supports(wheel_excluding_this_python: Path, backend: str) -> None:
    assert not run_pipx_cli(["install", "--backend", backend, str(wheel_excluding_this_python)])

    recorded: Final[str] = PipxMetadata(CTX.venvs / "needs-older").python_version or ""
    assert recorded != f"Python {sys.version_info.major}.{sys.version_info.minor}.{sys.version_info.micro}"


@pytest.fixture
def older_python(pipx_temp_env: None, monkeypatch: pytest.MonkeyPatch) -> str:
    # pipx_temp_env strips the system directories out of PATH, and pipx looks the interpreters up there
    del pipx_temp_env
    monkeypatch.setenv("PATH", os.environ["PATH_ORIG"])
    for minor in range(sys.version_info[1] - 1, int(MINIMUM_PYTHON_VERSION.split(".")[1]) - 1, -1):
        if (found := shutil.which(f"python3.{minor}")) is not None:
            return found
    pytest.skip("no supported Python older than the one running the tests")


@pytest.fixture
def wheel_excluding_this_python(project_excluding_this_python: Path, tmp_path: Path) -> Path:
    # installing the source tree builds it in an isolated environment on each Python pipx tries, which takes long enough
    # on the free-threaded CI runner to hit the timeout
    return make_wheel_in(project_excluding_this_python / "pyproject.toml", tmp_path).file


@pytest.fixture
def project_excluding_this_python(make_needs_project: Callable[[str], Path]) -> Path:
    return make_needs_project(f"<{sys.version_info.major}.{sys.version_info.minor}")


@pytest.fixture
def make_needs_project(tmp_path: Path) -> Callable[[str], Path]:
    def create(requires_python: str) -> Path:
        project: Final[Path] = tmp_path / "needs-older"
        (project / "needs_older").mkdir(parents=True, exist_ok=True)
        (project / "needs_older" / "__init__.py").touch()
        (project / "needs_older" / "main.py").write_text("def main() -> None:\n    print('needs-older')\n")
        (project / "pyproject.toml").write_text(
            '[build-system]\nrequires = ["flit-core"]\nbuild-backend = "flit_core.buildapi"\n\n'
            '[project]\nname = "needs-older"\nversion = "0.1"\ndescription = "Need another Python."\n'
            f'requires-python = "{requires_python}"\n'
            'scripts.needs-older = "needs_older.main:main"\n'
        )
        return project

    return create


@pytest.mark.usefixtures("older_python", "capsys")
def test_install_keeps_the_default_python_for_the_other_packages(project_excluding_this_python: Path) -> None:
    # a URL carries no name, so pipx meets the constraint while it resolves the names, before it builds any environment
    assert not run_pipx_cli(["install", "--backend", "pip", project_excluding_this_python.as_uri(), "pycowsay"])

    recorded: Final[str] = PipxMetadata(CTX.venvs / "pycowsay").python_version or ""
    assert recorded == f"Python {sys.version_info.major}.{sys.version_info.minor}.{sys.version_info.micro}"


@_REQUIRES_UV
@pytest.mark.parametrize(
    ("recorded", "other", "backend_args"),
    [
        pytest.param("pip", "uv", [], id="pip-default-backend"),
        pytest.param("pip", "uv", ["--backend", "uv"], id="pip-ignored-flag"),
        pytest.param("uv", "pip", [], id="uv-default-backend"),
        pytest.param("uv", "pip", ["--backend", "pip"], id="uv-ignored-flag"),
    ],
)
@pytest.mark.usefixtures("older_python", "capsys")
def test_install_force_moving_to_a_supported_python_keeps_recorded_install_options(
    *,
    make_needs_project: Callable[[str], Path],
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    recorded: str,
    other: str,
    backend_args: list[str],
) -> None:
    this_python: Final[str] = f"{sys.version_info.major}.{sys.version_info.minor}"
    write_wheel(tmp_path, "acme_toolkit", "1.0")
    assert not run_pipx_cli([
        "install",
        "--backend",
        recorded,
        f'--pip-args=--find-links="{tmp_path}"',
        "--preinstall",
        "acme-toolkit",
        str(make_needs_project(f">={this_python}")),
    ])
    monkeypatch.setenv("PIPX_DEFAULT_BACKEND", other)

    assert not run_pipx_cli(["install", "--force", *backend_args, str(make_needs_project(f"<{this_python}"))])

    venv_dir: Final[Path] = CTX.venvs / "needs-older"
    metadata: Final[PipxMetadata] = PipxMetadata(venv_dir)
    assert (
        metadata.backend,
        (metadata.python_version or "").startswith(f"Python {this_python}."),
        metadata.main_package.preinstall_packages,
        sorted(path.name for path in venv_dir.rglob("acme_toolkit-*.dist-info")),
    ) == (recorded, False, ["acme-toolkit"], ["acme_toolkit-1.0.dist-info"])

    assert find_links_locations(metadata.main_package.pip_args) == [str(tmp_path.resolve())]


@pytest.mark.usefixtures("pipx_temp_env")
@pytest.mark.parametrize("backend", ["pip", "uv"])
def test_forced_install_keeps_injected_distributions_on_the_same_python(backend: str, tmp_path: Path) -> None:
    app: Final[Path] = write_wheel(tmp_path, "tool", "1", requires=("plugin>=1",))
    write_wheel(tmp_path, "plugin", "1")
    source: Final[str] = f"--pip-args=--find-links='{tmp_path}'"
    assert not run_pipx_cli(["install", "--backend", backend, "--preinstall", "plugin", str(app), source])
    assert not run_pipx_cli(["inject", "--force", "tool", "plugin", source])
    write_wheel(tmp_path, "plugin", "2")

    assert not run_pipx_cli(["install", "--force", str(app), source])

    venv: Final[Venv] = Venv(CTX.venvs / "tool")
    assert (
        venv.get_venv_metadata_for_package("plugin", set()).package_version,
        venv.pipx_metadata.injected_packages["plugin"].package_version,
    ) == ("1", "1")


@_REQUIRES_UV
def test_install_force_restores_existing_package_when_no_python_matches(
    make_needs_project: Callable[[str], Path], mocker: MockerFixture
) -> None:
    python: Final[str] = f"{sys.version_info.major}.{sys.version_info.minor}"
    assert not run_pipx_cli(["install", "--backend", "uv", str(make_needs_project(f">={python}"))])
    project: Final[Path] = make_needs_project(f"<{python}")
    pyproject: Final[Path] = project / "pyproject.toml"
    pyproject.write_text(
        pyproject.read_text(encoding="utf-8").replace('version = "0.1"', 'version = "0.2"'), encoding="utf-8"
    )
    lookup = mocker.patch(
        "pipx.commands.install.interpreter_for", autospec=True, side_effect=PipxError("No compatible Python")
    )

    assert run_pipx_cli(["install", "--force", str(project)]) == 1

    lookup.assert_called_once()
    venv_dir: Final[Path] = CTX.venvs / "needs-older"
    assert (
        PipxMetadata(venv_dir).main_package.package_version,
        Venv(venv_dir).get_venv_metadata_for_package("needs-older", set()).package_version,
    ) == ("0.1", "0.1")


@_REQUIRES_UV
def test_install_uv_moves_off_a_default_python_below_the_lower_bound(
    make_needs_project: Callable[[str], Path], older_python: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("PIPX_DEFAULT_PYTHON", older_python)
    project: Final[Path] = make_needs_project(f">={sys.version_info.major}.{sys.version_info.minor}")

    assert not run_pipx_cli(["install", "--backend", "uv", str(project)])

    recorded: Final[str] = PipxMetadata(CTX.venvs / "needs-older").python_version or ""
    assert not recorded.startswith(f"Python {older_python.rsplit('python', 1)[1]}.")


@pytest.mark.parametrize("backend", [pytest.param("pip", id="pip"), pytest.param("uv", id="uv", marks=_REQUIRES_UV)])
def test_install_json_reports_the_python_it_moved_to_on_stderr(
    make_needs_project: Callable[[str], Path],
    older_python: str,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    backend: str,
) -> None:
    monkeypatch.setenv("PIPX_DEFAULT_PYTHON", older_python)
    project: Final[Path] = make_needs_project(f">={sys.version_info.major}.{sys.version_info.minor}")

    assert not run_pipx_cli(["install", "--output", "json", "--backend", backend, str(project)])

    captured = capsys.readouterr()
    assert (json.loads(captured.out)["status"], "This package needs Python >=" in captured.err) == ("success", True)


@pytest.mark.usefixtures("older_python")
def test_install_moving_to_a_supported_python_reports_no_pip_error(
    project_excluding_this_python: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    assert not run_pipx_cli(["install", "--backend", "pip", str(project_excluding_this_python)])

    assert "Fatal error from pip" not in capsys.readouterr().err


@pytest.mark.parametrize("backend", [pytest.param("pip", id="pip"), pytest.param("uv", id="uv", marks=_REQUIRES_UV)])
@pytest.mark.usefixtures("pipx_temp_env")
def test_install_refuses_a_named_python_the_package_rules_out(
    project_excluding_this_python: Path,
    backend: str,
    capsys: pytest.CaptureFixture[str],
) -> None:
    run_pipx_cli(["install", "--backend", backend, "--python", sys.executable, str(project_excluding_this_python)])

    assert "The Python you named does not satisfy" in capsys.readouterr().err


@pytest.mark.parametrize(
    ("working", "broken"),
    [
        pytest.param('version = "0.1"\n', 'version = "0.2"\ndependencies = ["unobtainable-package"]\n', id="build"),
        pytest.param('scripts.needs-older = "needs_older.main:main"\n', "", id="post-install"),
    ],
)
@pytest.mark.usefixtures("older_python", "capsys")
def test_install_force_failing_on_a_supported_python_keeps_the_environment(
    make_needs_project: Callable[[str], Path], working: str, broken: str
) -> None:
    project: Final[Path] = make_needs_project(f">={MINIMUM_PYTHON_VERSION}")
    assert not run_pipx_cli(["install", "--backend", "pip", str(project)])
    venv_dir: Final[Path] = CTX.venvs / "needs-older"
    recorded: Final[str] = (metadata_file := venv_dir / "pipx_metadata.json").read_text()
    (marker := venv_dir / "marker").touch()
    pyproject: Final[Path] = project / "pyproject.toml"
    pyproject.write_text(
        pyproject
        .read_text()
        .replace(f">={MINIMUM_PYTHON_VERSION}", f"<{sys.version_info.major}.{sys.version_info.minor}")
        .replace(working, broken)
    )

    assert run_pipx_cli(["install", "--force", str(project)])

    assert (marker.exists(), metadata_file.read_text()) == (True, recorded)


@pytest.mark.parametrize(
    ("command", "backend"),
    [
        pytest.param("install", "pip", id="force-pip"),
        pytest.param("install", "uv", id="force-uv", marks=_REQUIRES_UV),
        pytest.param("manifest", "pip", id="manifest-pip"),
        pytest.param("manifest-hide", "pip", id="manifest-hide"),
        pytest.param("manifest", "uv", id="manifest-uv", marks=_REQUIRES_UV),
        pytest.param("install-all", "pip", id="install-all"),
    ],
)
def test_python_fallback_restores_the_selected_injections(
    make_needs_project: Callable[[str], Path],
    older_python: str,
    mocker: MockerFixture,
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
    *,
    command: str,
    backend: str,
) -> None:
    # Resolve the host launcher separately from the install, which creates and uses both real interpreters.
    mocker.patch("pipx.commands.install.interpreter_for", autospec=True, return_value=older_python)
    project: Final[Path] = make_needs_project(f">={MINIMUM_PYTHON_VERSION}")
    venv_dir: Final[Path] = CTX.venvs / "needs-older"
    write_wheel(tmp_path, "plugin", "1.0")
    assert not run_pipx_cli(["install", "--backend", backend, str(project)])
    assert not run_pipx_cli([
        "inject",
        "--include-apps",
        "needs-older",
        "plugin>=1",
        "--pip-args",
        f'--no-index --find-links="{tmp_path}"',
    ])
    assert not run_pipx_cli(["pin", "needs-older", "--injected-only"])
    replacement: Final[Path] = write_wheel(tmp_path, "plugin", "2.0")
    initial_python: Final[str | None] = PipxMetadata(venv_dir).python_version
    make_needs_project(f"<{sys.version_info.major}.{sys.version_info.minor}")

    arguments, expected_version = _fallback_command(command, project, replacement, tmp_path, capsys)
    assert not run_pipx_cli(arguments)

    recorded: Final[PipxMetadata] = PipxMetadata(venv_dir)
    plugin = recorded.injected_packages["plugin"]
    assert (recorded.backend, recorded.python_version != initial_python) == (backend, True)
    assert (plugin.package_version, plugin.pinned, plugin.exposure.include_apps) == (expected_version, True, True)
    exposed: Final[bool] = command != "manifest-hide"
    assert recorded.exposure_enabled is exposed
    assert [(CTX.bin_dir / app_name(name)).is_file() for name in ("needs-older", "plugin")] == [exposed, exposed]


def _fallback_command(
    command: str, project: Path, replacement: Path, directory: Path, capsys: pytest.CaptureFixture[str]
) -> tuple[list[str], str]:
    if command in {"manifest", "manifest-hide"}:
        manifest: Final[Path] = _write_fallback_manifest(project, directory, exposed=command == "manifest")
        return ["manifest", "sync", str(manifest)], "1.0"
    if command == "install-all":
        capsys.readouterr()
        assert not run_pipx_cli(["list", "--json"])
        snapshot = json.loads(capsys.readouterr().out)
        plugin = snapshot["venvs"]["needs-older"]["metadata"]["injected_packages"]["plugin"]
        plugin.update(package_or_url=str(replacement), package_version="2.0", pip_args=[])
        path: Final[Path] = directory / "snapshot.json"
        path.write_text(json.dumps(snapshot), encoding="utf-8")
        return ["install-all", "--force", str(path)], "2.0"
    return ["install", "--force", str(project)], "1.0"


def _write_fallback_manifest(project: Path, directory: Path, *, exposed: bool = True) -> Path:
    manifest: Final[Path] = directory / "pipx.toml"
    manifest.write_text(
        '[project]\nname = "pipx-tools"\nversion = "1"\ndependencies = []\n'
        f'[dependency-groups]\nneeds-older = ["needs-older @ {project.as_uri()}"]\n[tool.pipx]\nversion = "1.0"\n'
        f"[tool.pipx.tools.needs-older]\nexpose = {str(exposed).lower()}\n",
        encoding="utf-8",
    )
    return manifest


@pytest.mark.parametrize("command", ["install", "manifest"])
def test_python_fallback_restores_environment_after_missing_injection(
    make_needs_project: Callable[[str], Path],
    older_python: str,
    mocker: MockerFixture,
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
    *,
    command: str,
) -> None:
    mocker.patch("pipx.commands.install.interpreter_for", autospec=True, return_value=older_python)
    project: Final[Path] = make_needs_project(f">={MINIMUM_PYTHON_VERSION}")
    assert not run_pipx_cli(["install", "--backend", "pip", str(project)])
    plugin: Final[Path] = write_wheel(tmp_path, "plugin", "1.0")
    assert not run_pipx_cli(["inject", "--include-apps", "needs-older", str(plugin)])
    venv: Final[Path] = CTX.venvs / "needs-older"
    metadata: Final[Path] = venv / "pipx_metadata.json"
    original: Final[bytes] = metadata.read_bytes()
    plugin.unlink()
    make_needs_project(f"<{sys.version_info.major}.{sys.version_info.minor}")

    arguments, _ = _fallback_command(command, project, plugin, tmp_path, capsys)
    assert run_pipx_cli(arguments)

    installed = Venv(venv).get_venv_metadata_for_package("plugin", set())
    assert (metadata.read_bytes(), installed.package_version) == (original, "1.0")
    assert all((CTX.bin_dir / app_name(name)).is_file() for name in ("needs-older", "plugin"))


def test_python_fallback_rolls_back_an_incompatible_pinned_injection(
    make_needs_project: Callable[[str], Path],
    older_python: str,
    mocker: MockerFixture,
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    mocker.patch("pipx.commands.install.interpreter_for", autospec=True, return_value=older_python)
    project: Final[Path] = make_needs_project(f">={MINIMUM_PYTHON_VERSION}")
    assert not run_pipx_cli(["install", "--backend", "pip", str(project)])
    current: Final[str] = f"{sys.version_info.major}.{sys.version_info.minor}"
    plugin: Final[Path] = write_wheel(tmp_path, "plugin", "1.0", requires_python=f">={current}")
    assert not run_pipx_cli(["inject", "needs-older", str(plugin), "--pip-args=--ignore-requires-python"])
    assert not run_pipx_cli(["pin", "needs-older", "--injected-only"])
    venv: Final[Path] = CTX.venvs / "needs-older"
    metadata: Final[Path] = venv / "pipx_metadata.json"
    original: Final[bytes] = metadata.read_bytes()
    make_needs_project(f"<{current}")

    assert run_pipx_cli(["install", "--force", str(project)])

    assert f"Cannot restore plugin in needs-older: it needs Python >={current}." in capsys.readouterr().err
    installed = Venv(venv).get_venv_metadata_for_package("plugin", set())
    assert (metadata.read_bytes(), installed.package_version, installed.unsupported_python) == (original, "1.0", None)


def test_forced_python_fallback_keeps_another_environments_launcher(
    make_needs_project: Callable[[str], Path], older_python: str, mocker: MockerFixture, tmp_path: Path
) -> None:
    mocker.patch("pipx.commands.install.interpreter_for", autospec=True, return_value=older_python)
    assert not run_pipx_cli(["install", "--backend", "pip", str(write_wheel(tmp_path, "plugin", "1.0"))])
    launcher: Final[Path] = CTX.bin_dir / app_name("plugin")
    original: Final[bytes] = launcher.read_bytes()
    project: Final[Path] = make_needs_project(f">={MINIMUM_PYTHON_VERSION}")
    assert not run_pipx_cli(["install", "--backend", "pip", str(project)])
    assert not run_pipx_cli(["inject", "--include-apps", "needs-older", str(write_wheel(tmp_path, "plugin", "2.0"))])
    make_needs_project(f"<{sys.version_info.major}.{sys.version_info.minor}")

    assert not run_pipx_cli(["install", "--force", str(project)])

    plugin = Venv(CTX.venvs / "needs-older").get_venv_metadata_for_package("plugin", set())
    assert (plugin.package_version, launcher.read_bytes()) == ("2.0", original)


def test_forced_python_fallback_recovers_the_main_launcher_after_a_collision(
    make_needs_project: Callable[[str], Path],
    older_python: str,
    mocker: MockerFixture,
    empty_project_wheel: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    mocker.patch("pipx.commands.install.interpreter_for", autospec=True, return_value=older_python)
    original: Final[str] = f">={MINIMUM_PYTHON_VERSION}"
    project: Final[Path] = make_needs_project(original)
    pyproject: Final[Path] = project / "pyproject.toml"
    pyproject.write_text(pyproject.read_text().replace("scripts.needs-older", "scripts.empty"))
    assert not run_pipx_cli(["install", "--backend", "pip", "--suffix=-project", str(project)])
    environment: Final[str] = "needs-older-project"
    assert not run_pipx_cli(["inject", "--include-apps", environment, str(empty_project_wheel)])
    destination: Final[Path] = CTX.bin_dir / app_name("empty-project")
    destination.unlink()
    pyproject.write_text(pyproject.read_text().replace(original, f"<{sys.version_info.major}.{sys.version_info.minor}"))
    interrupted = mocker.patch(
        "pipx.commands.common.expose_package_resources", autospec=True, side_effect=PipxError("Unable to expose app")
    )

    capsys.readouterr()
    assert run_pipx_cli(["install", "--force", "--suffix=-project", str(project)])
    assert "injected package" not in capsys.readouterr().out
    mocker.stop(interrupted)
    assert not run_pipx_cli(["pin", environment])

    source: Final[Path] = Venv(CTX.venvs / environment).bin_path / app_name("empty")
    assert destination.read_bytes() == source.read_bytes()


def test_manifest_publication_recovery_preserves_an_occupied_name(
    make_needs_project: Callable[[str], Path], older_python: str, mocker: MockerFixture, tmp_path: Path
) -> None:
    mocker.patch("pipx.commands.install.interpreter_for", autospec=True, return_value=older_python)
    project: Final[Path] = make_needs_project(f">={MINIMUM_PYTHON_VERSION}")
    plugin: Final[Path] = write_wheel(tmp_path, "plugin", "1.0")
    assert not run_pipx_cli(["install", "--backend", "pip", str(project)])
    assert not run_pipx_cli(["inject", "needs-older", str(plugin)])
    assert not run_pipx_cli(["unexpose", "needs-older"])
    (occupied := CTX.bin_dir / app_name("needs-older")).write_text("manual copy", encoding="utf-8")
    make_needs_project(f"<{sys.version_info.major}.{sys.version_info.minor}")
    manifest: Final[Path] = _write_fallback_manifest(project, tmp_path)
    interrupted = mocker.patch(
        "pipx.commands.common.expose_package_resources", autospec=True, side_effect=PipxError("Unable to expose app")
    )

    assert run_pipx_cli(["manifest", "sync", str(manifest)])
    mocker.stop(interrupted)
    assert not run_pipx_cli(["pin", "needs-older"])

    assert occupied.read_text(encoding="utf-8") == "manual copy"


@pytest.mark.parametrize(
    "backend",
    [
        pytest.param("pip", id="pip"),
        pytest.param("uv", id="uv", marks=_REQUIRES_UV),
    ],
)
@pytest.mark.usefixtures("older_python", "mocked_github_api", "capsys")
def test_interpreter_upgrade_keeps_the_standalone_python_the_package_rules_out(
    make_needs_project: Callable[[str], Path],
    standalone_python_index: Callable[[str], dict[str, float | list[tuple[str, str]]]],
    monkeypatch: pytest.MonkeyPatch,
    backend: str,
) -> None:
    this_minor: Final[str] = f"{sys.version_info.major}.{sys.version_info.minor}"
    project: Final[Path] = make_needs_project(f">={MINIMUM_PYTHON_VERSION}")
    assert not run_pipx_cli([
        "install",
        "--backend",
        backend,
        "--python",
        this_minor,
        "--fetch-python=always",
        str(project),
    ])
    standalone: Final[Path | None] = PipxMetadata(CTX.venvs / "needs-older").source_interpreter
    pyproject: Final[Path] = project / "pyproject.toml"
    pyproject.write_text(pyproject.read_text().replace(f">={MINIMUM_PYTHON_VERSION}", f"<{this_minor}"))
    newer_index: Final[dict[str, float | list[tuple[str, str]]]] = standalone_python_index(
        f"{this_minor}.{sys.version_info.micro + 1}"
    )
    monkeypatch.setattr(standalone_python, "get_or_update_index", lambda **_: newer_index)

    assert (
        run_pipx_cli(["interpreter", "upgrade"]),
        PipxMetadata(CTX.venvs / "needs-older").source_interpreter,
    ) == (
        1,
        standalone,
    )


@pytest.mark.parametrize(
    "command",
    [
        pytest.param("install-all", id="install-all"),
        pytest.param("upgrade-install", id="upgrade-install"),
        pytest.param("upgrade-unfinished", id="upgrade-unfinished"),
        pytest.param("reinstall", id="reinstall"),
        pytest.param("reinstall-all", id="reinstall-all"),
        pytest.param("repair", id="repair"),
    ],
)
@pytest.mark.usefixtures("pipx_temp_env")
def test_commands_forward_fetch_python_to_requires_python_fallback(
    command: str, tmp_path: Path, capsys: pytest.CaptureFixture[str], mocker: MockerFixture
) -> None:
    cli_args: Final[list[str]] = _prepare_fetch_python_command(command, tmp_path, capsys)
    fallback: Final[MockType] = mocker.patch(
        "pipx.commands.install.interpreter_for", autospec=True, side_effect=PipxError("stop after fallback")
    )

    assert run_pipx_cli(cli_args) == 1

    fallback.assert_called_once_with(SpecifierSet(_other_python_spec()), FetchPythonOptions.MISSING)


def _prepare_fetch_python_command(command: str, tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> list[str]:
    requires_python: Final[str] = _other_python_spec()
    wheels_dir: Final[Path] = tmp_path / "wheels"
    if command == "upgrade-install":
        write_wheel(wheels_dir, "oldtool", "1.0", requires_python=requires_python)
        return [
            "upgrade",
            "--install",
            "--fetch-python=missing",
            f"--pip-args=--no-index --find-links {wheels_dir.as_uri()}",
            "oldtool",
        ]

    wheel: Final[Path] = write_wheel(wheels_dir, "oldtool", "1.0")
    assert not run_pipx_cli(["install", "--backend", "pip", str(wheel)])
    if command == "install-all":
        capsys.readouterr()
        assert not run_pipx_cli(["list", "--json"])
        snapshot = json.loads(capsys.readouterr().out)
        snapshot["venvs"]["oldtool"]["metadata"]["source_interpreter"] = None
        spec_file: Final[Path] = tmp_path / "spec.json"
        spec_file.write_text(json.dumps(snapshot), encoding="utf-8")
        assert not run_pipx_cli(["uninstall", "oldtool"])
        write_wheel(wheels_dir, "oldtool", "1.0", requires_python=requires_python)
        return ["install-all", "--fetch-python=missing", str(spec_file)]

    write_wheel(wheels_dir, "oldtool", "1.0", requires_python=requires_python)
    if command == "reinstall":
        return ["reinstall", "--fetch-python=missing", "oldtool"]
    if command == "reinstall-all":
        return ["reinstall-all", "--fetch-python=missing"]
    if command == "repair":
        Venv(CTX.venvs / "oldtool").python_path.unlink()
        return ["repair", "--fetch-python=missing", "oldtool"]
    assert command == "upgrade-unfinished", command
    (CTX.venvs / "oldtool" / "pipx_unfinished_v2").touch()
    return ["upgrade", "--fetch-python=missing", "oldtool"]


def _other_python_spec() -> str:
    other_minor: Final[int] = 12 if sys.version_info.minor == 11 else sys.version_info.minor - 1
    return f"==3.{other_minor}.*"


@pytest.mark.parametrize(
    "command",
    [
        pytest.param("install-all", id="install-all"),
        pytest.param("reinstall", id="reinstall"),
    ],
)
@pytest.mark.usefixtures("pipx_temp_env")
def test_commands_forward_fetch_python_from_environment(
    command: str,
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
    monkeypatch: pytest.MonkeyPatch,
    mocker: MockerFixture,
) -> None:
    cli_args: Final[list[str]] = [
        arg for arg in _prepare_fetch_python_command(command, tmp_path, capsys) if arg != "--fetch-python=missing"
    ]
    monkeypatch.setattr(main, "_FETCH_PYTHON", FetchPythonOptions.MISSING)
    fallback: Final[MockType] = mocker.patch(
        "pipx.commands.install.interpreter_for", autospec=True, side_effect=PipxError("stop after fallback")
    )

    assert run_pipx_cli(cli_args) == 1

    fallback.assert_called_once_with(SpecifierSet(_other_python_spec()), FetchPythonOptions.MISSING)


@pytest.mark.usefixtures("pipx_temp_env", "capsys")
def test_reinstall_fetches_standalone_python_when_package_excludes_default(
    older_python: str, tmp_path: Path, mocker: MockerFixture
) -> None:
    wheels_dir: Final[Path] = tmp_path / "wheels"
    wheel: Final[Path] = write_wheel(wheels_dir, "oldtool", "1.0")
    assert not run_pipx_cli(["install", "--backend", "pip", str(wheel)])
    write_wheel(wheels_dir, "oldtool", "1.0", requires_python=f"<{sys.version_info.major}.{sys.version_info.minor}")

    def resolve(minor: str, fetch: FetchPythonOptions) -> str:
        if fetch is FetchPythonOptions.MISSING:
            return older_python
        raise InterpreterResolutionError(source="PATH", version=minor)

    mocker.patch("pipx.requires_python.find_python_interpreter", side_effect=resolve, autospec=True)

    assert not run_pipx_cli(["reinstall", "--fetch-python=missing", "oldtool"])

    recorded: Final[str] = PipxMetadata(CTX.venvs / "oldtool").python_version or ""
    assert recorded != f"Python {sys.version_info.major}.{sys.version_info.minor}.{sys.version_info.micro}"


@pytest.mark.usefixtures("pipx_temp_env", "capsys")
def test_upgrade_install_with_explicit_python_does_not_fetch_on_unfinished_venv(
    tmp_path: Path, mocker: MockerFixture
) -> None:
    wheels_dir: Final[Path] = tmp_path / "wheels"
    wheel: Final[Path] = write_wheel(wheels_dir, "oldtool", "1.0")
    assert not run_pipx_cli(["install", "--backend", "pip", str(wheel)])
    write_wheel(wheels_dir, "oldtool", "1.0", requires_python=_other_python_spec())
    venv_dir: Final[Path] = CTX.venvs / "oldtool"
    initial_python: Final[str | None] = PipxMetadata(venv_dir).python_version
    (venv_dir / "pipx_unfinished_v2").touch()
    fallback: Final[MockType] = mocker.patch(
        "pipx.commands.install.interpreter_for", autospec=True, side_effect=PipxError("stop after fallback")
    )

    assert run_pipx_cli(["upgrade", "--install", "--python", sys.executable, "--fetch-python=missing", "oldtool"]) == 1

    fallback.assert_called_once_with(SpecifierSet(_other_python_spec()), FetchPythonOptions.NEVER)
    assert PipxMetadata(venv_dir).python_version == initial_python


@pytest.mark.usefixtures("pipx_temp_env", "capsys")
def test_upgrade_install_with_explicit_python_keeps_existing_interpreter_on_unfinished_venv(
    older_python: str, tmp_path: Path
) -> None:
    wheels_dir: Final[Path] = tmp_path / "wheels"
    wheel: Final[Path] = write_wheel(
        wheels_dir, "oldtool", "1.0", requires_python=f"<{sys.version_info.major}.{sys.version_info.minor}"
    )
    assert not run_pipx_cli(["install", "--backend", "pip", "--python", older_python, str(wheel)])
    venv_dir: Final[Path] = CTX.venvs / "oldtool"
    initial_python: Final[str | None] = PipxMetadata(venv_dir).python_version
    (venv_dir / "pipx_unfinished_v2").touch()

    assert not run_pipx_cli(["upgrade", "--install", "--python", sys.executable, "--fetch-python=missing", "oldtool"])

    assert PipxMetadata(venv_dir).python_version == initial_python
