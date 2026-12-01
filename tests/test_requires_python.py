from __future__ import annotations

import json
import os
import shutil
import sys
from pathlib import Path
from subprocess import CompletedProcess
from typing import TYPE_CHECKING, Final, NamedTuple, TypeAlias

import pytest
from flit_core.wheel import make_wheel_in
from packaging.specifiers import SpecifierSet

from harness import run_pipx_cli
from pipx import standalone_python
from pipx.commands.transaction import is_unfinished, marked_unfinished
from pipx.constants import MINIMUM_PYTHON_VERSION, FetchPythonOptions
from pipx.interpreter import InterpreterResolutionError
from pipx.paths import CTX
from pipx.pipx_metadata_file import PipxMetadata
from pipx.requires_python import interpreter_for, rejected_constraint, unsatisfied_constraint
from pipx.util import PipxError

if TYPE_CHECKING:
    from collections.abc import Callable

    from pytest_mock import MockerFixture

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


def test_interpreter_for_takes_the_newest_installed_match(
    fake_interpreters: _FakeInterpreters,
) -> None:
    fake_interpreters({"3.11": "3.11.9", "3.10": "3.10.14"}, {})

    assert interpreter_for(SpecifierSet("<3.12"), FetchPythonOptions.NEVER) == "/py/3.11.9"


@pytest.fixture
def fake_interpreters(mocker: MockerFixture) -> _FakeInterpreters:
    # minor X.Y resolves to the installed full version; a missing minor downloads the fetched one when allowed
    def install(installed: dict[str, str], fetched: dict[str, str]) -> None:
        def resolve(minor: str, fetch: FetchPythonOptions) -> str:
            if minor in installed:
                return f"/py/{installed[minor]}"
            if fetch is FetchPythonOptions.MISSING and minor in fetched:
                return f"/downloaded/{fetched[minor]}"
            raise InterpreterResolutionError(source="the system", version=minor)

        mocker.patch("pipx.requires_python.find_python_interpreter", side_effect=resolve, autospec=True)
        mocker.patch(
            "pipx.requires_python.run_subprocess",
            side_effect=lambda cmd, **_: CompletedProcess(cmd, 0, stdout=f"{cmd[0].rsplit('/', 1)[1]}\n"),
            autospec=True,
        )

    return install


def test_interpreter_for_skips_a_version_the_system_lacks(
    fake_interpreters: _FakeInterpreters,
) -> None:
    fake_interpreters({"3.11": "3.11.9"}, {})

    assert interpreter_for(SpecifierSet("<3.13"), FetchPythonOptions.NEVER) == "/py/3.11.9"


def test_interpreter_for_accepts_a_patch_above_a_lower_bound(
    fake_interpreters: _FakeInterpreters,
) -> None:
    fake_interpreters({"3.13": "3.13.7"}, {})

    assert interpreter_for(SpecifierSet(">=3.13.5,<3.14"), FetchPythonOptions.NEVER) == "/py/3.13.7"


def test_interpreter_for_rejects_a_patch_above_an_upper_bound(
    fake_interpreters: _FakeInterpreters,
) -> None:
    fake_interpreters({"3.14": "3.14.6", "3.13": "3.13.7"}, {})

    assert interpreter_for(SpecifierSet("<3.14.1"), FetchPythonOptions.NEVER) == "/py/3.13.7"


def test_interpreter_for_rejects_every_patch_below_a_lower_bound(
    fake_interpreters: _FakeInterpreters,
) -> None:
    fake_interpreters({"3.13": "3.13.2"}, {})

    with pytest.raises(PipxError, match="--fetch-python=missing"):
        interpreter_for(SpecifierSet(">=3.13.5,<3.14"), FetchPythonOptions.NEVER)


def test_interpreter_for_fetches_when_the_caller_allows_it(
    fake_interpreters: _FakeInterpreters,
) -> None:
    fake_interpreters({}, {"3.11": "3.11.9"})

    assert interpreter_for(SpecifierSet("==3.11.*"), FetchPythonOptions.MISSING) == "/downloaded/3.11.9"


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
def test_install_force_moving_to_a_supported_python_keeps_the_recorded_backend(
    make_needs_project: Callable[[str], Path],
    monkeypatch: pytest.MonkeyPatch,
    recorded: str,
    other: str,
    backend_args: list[str],
) -> None:
    this_python: Final[str] = f"{sys.version_info.major}.{sys.version_info.minor}"
    assert not run_pipx_cli(["install", "--backend", recorded, str(make_needs_project(f">={this_python}"))])
    monkeypatch.setenv("PIPX_DEFAULT_BACKEND", other)

    assert not run_pipx_cli(["install", "--force", *backend_args, str(make_needs_project(f"<{this_python}"))])

    metadata: Final[PipxMetadata] = PipxMetadata(CTX.venvs / "needs-older")
    assert (metadata.backend, (metadata.python_version or "").startswith(f"Python {this_python}.")) == (recorded, False)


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


class _InstalledWheel(NamedTuple):
    wheel: Path
    project: Path
    python: Path
    venv: Path


@pytest.fixture(params=[pytest.param("pip", id="pip"), pytest.param("uv", id="uv", marks=_REQUIRES_UV)])
def installed_wheel(
    request: pytest.FixtureRequest,
    older_python: str,
    make_needs_project: Callable[[str], Path],
    tmp_path: Path,
) -> _InstalledWheel:
    del older_python  # the fallback must be available on PATH for the regression
    project: Final[Path] = make_needs_project(f">={MINIMUM_PYTHON_VERSION}")
    wheel: Final[Path] = make_wheel_in(project / "pyproject.toml", tmp_path).file
    python: Final[Path] = Path(sys._base_executable).resolve()  # ruff:ignore[private-member-access]  # bypass the test venv
    assert not run_pipx_cli(["install", "--backend", request.param, "--python", str(python), str(wheel)])
    venv: Final[Path] = CTX.venvs / "needs-older"
    assert PipxMetadata(venv).source_interpreter == python
    return _InstalledWheel(wheel, project, python, venv)


def _exclude_installed_python(installed: _InstalledWheel) -> None:
    pyproject: Final[Path] = installed.project / "pyproject.toml"
    lower_bound: Final[str] = f">={MINIMUM_PYTHON_VERSION}"
    constraint: Final[str] = f"{lower_bound},<{sys.version_info.major}.{sys.version_info.minor}"
    pyproject.write_text(pyproject.read_text().replace(lower_bound, constraint))
    assert make_wheel_in(pyproject, installed.wheel.parent).file == installed.wheel


def test_install_all_refuses_incompatible_snapshot_python(
    installed_wheel: _InstalledWheel, capsys: pytest.CaptureFixture[str], tmp_path: Path
) -> None:
    capsys.readouterr()
    assert not run_pipx_cli(["list", "--output", "json"])
    snapshot: Final[Path] = tmp_path / "pipx.json"
    snapshot.write_text(capsys.readouterr().out, encoding="utf-8")
    assert not run_pipx_cli(["uninstall", "needs-older"])

    assert not run_pipx_cli(["install-all", str(snapshot)])
    assert PipxMetadata(installed_wheel.venv).source_interpreter == installed_wheel.python
    assert not run_pipx_cli(["uninstall", "needs-older"])
    _exclude_installed_python(installed_wheel)

    assert run_pipx_cli(["install-all", "--python", str(installed_wheel.python), str(snapshot)]) == 1
    assert "The Python you named does not satisfy" in capsys.readouterr().err
    assert not installed_wheel.venv.exists()

    exit_code: Final[int] = run_pipx_cli(["install-all", str(snapshot)])
    assert (exit_code, PipxMetadata(installed_wheel.venv).source_interpreter) == (1, None)
    assert "The selected Python does not satisfy" in capsys.readouterr().err
    assert not installed_wheel.venv.exists()


@pytest.mark.parametrize(
    "command", [pytest.param(["upgrade", "needs-older"], id="upgrade"), pytest.param(["upgrade-all"], id="upgrade-all")]
)
def test_upgrade_refuses_incompatible_unfinished_venv_python(
    installed_wheel: _InstalledWheel, capsys: pytest.CaptureFixture[str], command: list[str]
) -> None:
    msg = "interrupted"
    with pytest.raises(RuntimeError, match=msg), marked_unfinished(installed_wheel.venv):
        raise RuntimeError(msg)
    _exclude_installed_python(installed_wheel)

    exit_code: Final[int] = run_pipx_cli(command)
    assert (exit_code, PipxMetadata(installed_wheel.venv).source_interpreter) == (1, installed_wheel.python)
    assert "The selected Python does not satisfy" in capsys.readouterr().err
    assert is_unfinished(installed_wheel.venv)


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
