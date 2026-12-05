from __future__ import annotations

import json
import os
import shutil
import subprocess
import sys
import zipfile
from pathlib import Path
from subprocess import CompletedProcess
from typing import TYPE_CHECKING, Final, TypeAlias

import pytest
from flit_core.wheel import make_wheel_in
from packaging.specifiers import SpecifierSet

from harness import app_name, run_pipx_cli, write_wheel
from pipx import standalone_python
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
    probe: Final[MockType] = mocker.patch(
        "pipx.requires_python.run_subprocess", autospec=True, return_value=CompletedProcess([], 0, stdout="3.14.0\n")
    )

    assert unsatisfied_by_interpreter("<3.14", "python") == SpecifierSet("<3.14")

    assert probe.call_args.args[0][:4] == ["python", "-I", "-S", "-c"]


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
    "backend",
    [
        pytest.param("pip", id="pip"),
        pytest.param("uv", id="uv", marks=_REQUIRES_UV),
    ],
)
@pytest.mark.parametrize(
    ("initial_args", "rebuild_args"),
    [
        pytest.param(
            lambda backend, manifest: ["manifest", "sync", "--backend", backend, str(manifest)],
            lambda backend, manifest: ["manifest", "sync", "--backend", backend, str(manifest)],
            id="manifest-sync",
        ),
        pytest.param(
            lambda backend, _: ["install", "--backend", backend, "tool"],
            lambda backend, _: ["install", "--force", "--backend", backend, "tool"],
            id="install-force",
        ),
    ],
)
@pytest.mark.usefixtures("older_python", "capsys")
def test_requires_python_rebuild_keeps_injected_packages(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    backend: str,
    initial_args: Callable[[str, Path], list[str]],
    rebuild_args: Callable[[str, Path], list[str]],
) -> None:
    this_python: Final[str] = f"{sys.version_info.major}.{sys.version_info.minor}"
    default_index: Final[Path] = tmp_path / "default-index"
    private_index: Final[Path] = tmp_path / "private-index"
    _publish_simple_wheel(default_index, "tool", "1.0", message="tool 1.0")
    _publish_simple_wheel(private_index, "plugin", "1.0", message="private plugin 1.0", scripts=("plugin", "shared"))
    _publish_simple_wheel(default_index, "other", "1.0", message="other shared", scripts=("shared",))
    base_index: Final[str] = os.environ["PIP_INDEX_URL"]
    monkeypatch.setenv("PIP_INDEX_URL", default_index.as_uri())
    monkeypatch.setenv("PIP_EXTRA_INDEX_URL", base_index)
    monkeypatch.setenv("UV_INDEX_URL", default_index.as_uri())
    monkeypatch.setenv("UV_OFFLINE", "1")
    monkeypatch.setenv("UV_NO_INDEX", "0")

    assert not run_pipx_cli(["install", "--backend", backend, "other"])
    manifest: Final[Path] = _tool_manifest(tmp_path)
    assert not run_pipx_cli(initial_args(backend, manifest))
    assert not run_pipx_cli([
        "inject",
        "--include-apps",
        "--index-url",
        private_index.as_uri(),
        "tool",
        "plugin",
    ])
    assert not run_pipx_cli(["pin", "tool", "--injected-only"])

    _publish_simple_wheel(
        default_index, "tool", "2.0", message="tool 2.0", requires_python=f"<{this_python}", replace_existing=True
    )
    _publish_simple_wheel(default_index, "plugin", "1.0", message="default plugin 1.0")
    _publish_simple_wheel(private_index, "plugin", "2.0", message="private plugin 2.0")

    assert not run_pipx_cli(rebuild_args(backend, manifest))

    venv_dir: Final[Path] = CTX.venvs / "tool"
    metadata: Final[PipxMetadata] = PipxMetadata(venv_dir)
    plugin_info = metadata.injected_packages.get("plugin")
    assert plugin_info is not None
    assert (
        metadata.main_package.package_version,
        (metadata.python_version or "").startswith(f"Python {this_python}."),
        plugin_info.package_version,
        plugin_info.pinned,
        plugin_info.exposure.include_apps,
        plugin_info.pip_args,
        (CTX.bin_dir / app_name("plugin")).is_file(),
    ) == ("2.0", False, "1.0", True, True, ["--index-url", private_index.as_uri()], True)
    assert subprocess.check_output([CTX.bin_dir / app_name("plugin")], text=True).strip() == "private plugin 1.0"
    assert subprocess.check_output([CTX.bin_dir / app_name("shared")], text=True).strip() == "other shared"

    _publish_simple_wheel(
        default_index,
        "tool",
        "2.1",
        message="tool 2.1",
        requires_python=f"<{this_python}",
        requires=("plugin",),
        replace_existing=True,
    )
    assert not run_pipx_cli(["upgrade", "tool"])
    assert subprocess.check_output([CTX.bin_dir / app_name("plugin")], text=True).strip() == "private plugin 1.0"


def _publish_simple_wheel(
    index: Path,
    name: str,
    version: str,
    *,
    message: str,
    requires_python: str = "",
    requires: tuple[str, ...] = (),
    scripts: tuple[str, ...] = (),
    replace_existing: bool = False,
) -> Path:
    dist_info: Final[str] = f"{name}-{version}.dist-info"
    script_names: Final[tuple[str, ...]] = scripts or (name,)
    members: Final[dict[str, str]] = {
        f"{name}.py": f"def main() -> None:\n    print({message!r})\n",
        f"{dist_info}/METADATA": "".join([
            f"Metadata-Version: 2.1\nName: {name}\nVersion: {version}\n",
            f"Requires-Python: {requires_python}\n" if requires_python else "",
            *(f"Requires-Dist: {requirement}\n" for requirement in requires),
        ]),
        f"{dist_info}/WHEEL": "Wheel-Version: 1.0\nRoot-Is-Purelib: true\nTag: py3-none-any\n",
        f"{dist_info}/entry_points.txt": "[console_scripts]\n"
        + "".join(f"{script} = {name}:main\n" for script in script_names),
    }
    project: Final[Path] = index / name
    project.mkdir(parents=True, exist_ok=True)
    if replace_existing:
        for existing_wheel in project.glob("*.whl"):
            existing_wheel.unlink()
    wheel_path: Final[Path] = project / f"{name}-{version}-py3-none-any.whl"
    with zipfile.ZipFile(wheel_path, "w") as archive:
        for member, content in members.items():
            archive.writestr(member, content)
        archive.writestr(
            f"{dist_info}/RECORD", "".join(f"{member},,\n" for member in [*members, f"{dist_info}/RECORD"])
        )
    links: Final[str] = "".join(f'<a href="{wheel.name}">{wheel.name}</a>\n' for wheel in sorted(project.glob("*.whl")))
    (project / "index.html").write_text(links, encoding="utf-8")
    return wheel_path


def _tool_manifest(tmp_path: Path, *, expose: bool = True) -> Path:
    manifest: Final[Path] = tmp_path / "pipx.toml"
    manifest.write_text(
        "[project]\n"
        'name = "tools"\n'
        'version = "1"\n'
        "dependencies = []\n"
        'requires-python = ">=3.10"\n\n'
        "[dependency-groups]\n"
        'tool = ["tool"]\n\n'
        "[tool.pipx]\n"
        'version = "1.0"\n\n'
        "[tool.pipx.tools.tool]\n"
        f"expose = {'true' if expose else 'false'}\n",
        encoding="utf-8",
    )
    return manifest


@pytest.mark.parametrize(
    ("initial_args", "rebuild_args"),
    [
        pytest.param(
            lambda manifest: ["manifest", "sync", "--backend", "pip", str(manifest)],
            lambda manifest: ["manifest", "sync", "--backend", "pip", str(manifest)],
            id="manifest-sync",
        ),
        pytest.param(
            lambda _: ["install", "--backend", "pip", "tool"],
            lambda _: ["install", "--force", "--backend", "pip", "tool"],
            id="install-force",
        ),
    ],
)
@pytest.mark.usefixtures("older_python", "capsys")
def test_requires_python_rebuild_restores_environment_when_reinjection_fails(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    initial_args: Callable[[Path], list[str]],
    rebuild_args: Callable[[Path], list[str]],
) -> None:
    this_python: Final[str] = f"{sys.version_info.major}.{sys.version_info.minor}"
    default_index: Final[Path] = tmp_path / "default-index"
    _publish_simple_wheel(default_index, "tool", "1.0", message="tool 1.0")
    plugin_wheel: Final[Path] = _publish_simple_wheel(tmp_path / "local", "plugin", "1.0", message="plugin 1.0")
    base_index: Final[str] = os.environ["PIP_INDEX_URL"]
    monkeypatch.setenv("PIP_INDEX_URL", default_index.as_uri())
    monkeypatch.setenv("PIP_EXTRA_INDEX_URL", base_index)

    manifest: Final[Path] = _tool_manifest(tmp_path)
    assert not run_pipx_cli(initial_args(manifest))
    assert not run_pipx_cli(["inject", "--include-apps", "tool", str(plugin_wheel)])
    plugin_wheel.unlink()

    _publish_simple_wheel(
        default_index, "tool", "2.0", message="tool 2.0", requires_python=f"<{this_python}", replace_existing=True
    )

    assert run_pipx_cli(rebuild_args(manifest)) == 1

    venv_dir: Final[Path] = CTX.venvs / "tool"
    metadata: Final[PipxMetadata] = PipxMetadata(venv_dir)
    assert (
        metadata.main_package.package_version,
        (metadata.python_version or "").startswith(f"Python {this_python}."),
        "plugin" in metadata.injected_packages,
        (CTX.bin_dir / app_name("tool")).is_file(),
        (CTX.bin_dir / app_name("plugin")).is_file(),
    ) == ("1.0", True, True, True, True)


@pytest.mark.usefixtures("older_python")
def test_requires_python_rebuild_rolls_back_when_reinjection_changes_main(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    this_python: Final[str] = f"{sys.version_info.major}.{sys.version_info.minor}"
    default_index: Final[Path] = tmp_path / "default-index"
    private_index: Final[Path] = tmp_path / "private-index"
    _publish_simple_wheel(default_index, "tool", "1.0", message="tool 1.0")
    _publish_simple_wheel(private_index, "tool", "1.0", message="tool 1.0")
    _publish_simple_wheel(private_index, "plugin", "1.0", message="plugin 1.0", requires=("tool==1.0",))
    base_index: Final[str] = os.environ["PIP_INDEX_URL"]
    monkeypatch.setenv("PIP_INDEX_URL", default_index.as_uri())
    monkeypatch.setenv("PIP_EXTRA_INDEX_URL", base_index)

    assert not run_pipx_cli(["install", "--backend", "pip", "tool"])
    assert not run_pipx_cli(["inject", "--include-apps", "--index-url", private_index.as_uri(), "tool", "plugin"])

    _publish_simple_wheel(
        default_index, "tool", "2.0", message="tool 2.0", requires_python=f"<{this_python}", replace_existing=True
    )
    capsys.readouterr()

    assert run_pipx_cli(["install", "--force", "--backend", "pip", "tool"]) == 1

    metadata: Final[PipxMetadata] = PipxMetadata(CTX.venvs / "tool")
    assert (
        "Reinjecting packages changed tool from 2.0 to 1.0." in " ".join(capsys.readouterr().err.split()),
        metadata.main_package.package_version,
        (metadata.python_version or "").startswith(f"Python {this_python}."),
        "plugin" in metadata.injected_packages,
    ) == (True, "1.0", True, True)


@pytest.mark.usefixtures("older_python", "capsys")
def test_manifest_sync_requires_python_rebuild_respects_expose_false(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    this_python: Final[str] = f"{sys.version_info.major}.{sys.version_info.minor}"
    default_index: Final[Path] = tmp_path / "default-index"
    _publish_simple_wheel(default_index, "tool", "1.0", message="tool 1.0")
    _publish_simple_wheel(default_index, "plugin", "1.0", message="plugin 1.0")
    base_index: Final[str] = os.environ["PIP_INDEX_URL"]
    monkeypatch.setenv("PIP_INDEX_URL", default_index.as_uri())
    monkeypatch.setenv("PIP_EXTRA_INDEX_URL", base_index)

    assert not run_pipx_cli(["manifest", "sync", "--backend", "pip", str(_tool_manifest(tmp_path))])
    assert not run_pipx_cli(["inject", "--include-apps", "tool", "plugin"])

    _publish_simple_wheel(
        default_index, "tool", "2.0", message="tool 2.0", requires_python=f"<{this_python}", replace_existing=True
    )

    assert not run_pipx_cli(["manifest", "sync", "--backend", "pip", str(_tool_manifest(tmp_path, expose=False))])

    metadata: Final[PipxMetadata] = PipxMetadata(CTX.venvs / "tool")
    assert (
        metadata.main_package.package_version,
        metadata.exposure_enabled,
        metadata.injected_packages["plugin"].exposure.include_apps,
        (CTX.bin_dir / app_name("tool")).exists(),
        (CTX.bin_dir / app_name("plugin")).exists(),
    ) == ("2.0", False, True, False, False)
