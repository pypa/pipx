from __future__ import annotations

import hashlib
import json
import sys
from pathlib import Path
from subprocess import CompletedProcess
from tempfile import TemporaryDirectory
from typing import TYPE_CHECKING, Final
from urllib.parse import urlsplit
from urllib.request import url2pathname
from zipfile import ZipFile

import pytest

from harness import run_pipx_cli, write_wheel
from pipx.backends.uv import UvBackend
from pipx.paths import CTX
from pipx.replay_wheels import check_replay_wheel_transport, materialize_replay_wheel, select_replay_wheel
from pipx.util import PipxError
from pipx.venv import Venv

if TYPE_CHECKING:
    from pytest_mock import MockerFixture


@pytest.mark.parametrize("backend", ["pip", "uv"])
@pytest.mark.usefixtures("pipx_temp_env")
def test_select_replay_wheel_uses_source_and_pin_without_installing(backend: str, tmp_path: Path) -> None:
    assert not run_pipx_cli(["install", "--backend", backend, str(write_wheel(tmp_path, "tool", "1"))])
    source: Final[Path] = tmp_path / "plugins with spaces"
    selected = write_wheel(source, "plugin", "1", requires=("helper",))
    write_wheel(source, "plugin", "2")
    venv: Final[Venv] = Venv(CTX.venvs / "tool")

    uri = select_replay_wheel(venv, "plugin===1", ["--no-index", "-f", str(source), "--no-compile"], None, tmp_path)
    location = urlsplit(uri)
    staged = Path(url2pathname(location.path))
    assert staged.is_relative_to(tmp_path)
    assert staged != selected
    assert (staged.name, staged.read_bytes()) == (selected.name, selected.read_bytes())
    assert location.fragment == f"sha256={hashlib.sha256(selected.read_bytes()).hexdigest()}"
    assert not venv.has_package("plugin")


@pytest.mark.parametrize("backend", ["pip", "uv"])
@pytest.mark.usefixtures("pipx_temp_env")
def test_select_replay_wheel_requires_an_available_wheel(backend: str, tmp_path: Path) -> None:
    assert not run_pipx_cli(["install", "--backend", backend, str(write_wheel(tmp_path, "tool", "1"))])
    with pytest.raises(PipxError):
        select_replay_wheel(Venv(CTX.venvs / "tool"), "missing_plugin", ["--no-index"], None, tmp_path)


@pytest.mark.usefixtures("pipx_temp_env")
@pytest.mark.parametrize(
    ("spec", "args", "message"),
    [
        pytest.param("plugin", ["--requirement", "deps.txt"], "installer option '--requirement'", id="requirements"),
        pytest.param("plugin @ file:///plugin.whl", [], "requires a named package", id="direct"),
    ],
)
def test_select_replay_wheel_declines_additional_sources(
    spec: str, args: list[str], message: str, tmp_path: Path
) -> None:
    with pytest.raises(PipxError, match=message):
        select_replay_wheel(Venv(CTX.venvs / "tool"), spec, args, None, tmp_path)


@pytest.mark.parametrize("backend", ["pip", "uv"])
@pytest.mark.usefixtures("pipx_temp_env")
def test_select_replay_wheel_with_an_inactive_marker(backend: str, tmp_path: Path) -> None:
    assert not run_pipx_cli(["install", "--backend", backend, str(write_wheel(tmp_path, "tool", "1"))])
    with pytest.raises(PipxError, match="wheel for plugin"):
        select_replay_wheel(Venv(CTX.venvs / "tool"), 'plugin; python_version < "1"', ["--no-index"], None, tmp_path)


@pytest.mark.usefixtures("pipx_temp_env")
def test_uv_replay_prefers_a_wheel_tag_for_the_interpreter(tmp_path: Path) -> None:
    assert not run_pipx_cli([
        "install",
        "--backend",
        "uv",
        "--python",
        sys.executable,
        str(write_wheel(tmp_path, "tool", "1")),
    ])
    universal: Final[Path] = write_wheel(tmp_path, "plugin", "1")
    tag = f"py{sys.version_info.major}{sys.version_info.minor}-none-any"
    preferred: Final[Path] = universal.with_name(f"plugin-1-{tag}.whl")
    with ZipFile(universal) as source, ZipFile(preferred, "w") as wheel:
        for member in source.namelist():
            wheel.writestr(member, source.read(member).replace(b"Tag: py3-none-any", f"Tag: {tag}".encode()))
    uri = select_replay_wheel(Venv(CTX.venvs / "tool"), "plugin", ["--no-index", "-f", str(tmp_path)], None, tmp_path)
    assert (Path(url2pathname(urlsplit(uri).path)).name, urlsplit(uri).fragment) == (
        preferred.name,
        f"sha256={hashlib.sha256(preferred.read_bytes()).hexdigest()}",
    )


@pytest.mark.usefixtures("pipx_temp_env")
@pytest.mark.parametrize(
    ("location", "digest", "message"),
    [
        pytest.param("plugin.tar.gz", "0" * 64, "Invalid wheel", id="missing-wheel-filename"),
        pytest.param("other-1-py3-none-any.whl", "0" * 64, "does not satisfy", id="other-package"),
        pytest.param("plugin-1-py3-none-any.whl", "", "SHA-256", id="missing-digest"),
    ],
)
def test_pip_replay_validates_the_artifact_in_the_report(
    location: str, digest: str, message: str, tmp_path: Path, mocker: MockerFixture
) -> None:
    assert not run_pipx_cli(["install", "--backend", "pip", str(write_wheel(tmp_path, "tool", "1"))])
    write_wheel(tmp_path, "plugin", "1")
    venv: Final[Venv] = Venv(CTX.venvs / "tool")
    read_text = Path.read_text

    def read_report(path: Path, encoding: str | None = None) -> str:
        if path.name == "report.json":
            download = {"url": location, "archive_info": {"hashes": {"sha256": digest}}}
            return json.dumps({"install": [{"download_info": download}]})
        return read_text(path, encoding=encoding)

    mocker.patch.object(Path, "read_text", autospec=True, side_effect=read_report)
    with pytest.raises(PipxError, match=message):
        select_replay_wheel(venv, "plugin", ["--no-index", "-f", str(tmp_path)], None, tmp_path)


@pytest.mark.parametrize(
    ("backend", "scheme"), [pytest.param("pip", "file", id="pip"), pytest.param("uv", "http", id="uv")]
)
@pytest.mark.usefixtures("pipx_temp_env")
def test_direct_remote_wheel_uses_its_own_backend(
    backend: str, scheme: str, tmp_path: Path, pipx_local_pypiserver: str, package_cache_dir: Path
) -> None:
    assert not run_pipx_cli(["install", "--backend", backend, str(write_wheel(tmp_path, "tool", "1"))])
    wheel = next(package_cache_dir.glob("pycowsay-*.whl"))
    source = f"{pipx_local_pypiserver.removesuffix('simple/')}packages/{wheel.name}"
    location = urlsplit(materialize_replay_wheel(Venv(CTX.venvs / "tool"), "pycowsay", source, [], tmp_path))
    assert (location.fragment, location.scheme) == (f"sha256={hashlib.sha256(wheel.read_bytes()).hexdigest()}", scheme)
    assert Path(url2pathname(location.path)).name == wheel.name


@pytest.mark.usefixtures("pipx_temp_env")
def test_direct_wheel_detects_an_unexpected_digest(tmp_path: Path) -> None:
    source = write_wheel(tmp_path, "plugin", "1").as_uri()
    with pytest.raises(PipxError, match="differs from the selected SHA-256"):
        materialize_replay_wheel(Venv(CTX.venvs / "tool"), "plugin", f"{source}#sha256={'0' * 64}", [], tmp_path)


@pytest.mark.parametrize(
    ("source", "consumer"),
    [
        pytest.param(["--offline"], [], id="offline"),
        pytest.param([], ["--config-file", "other.toml"], id="config"),
        pytest.param(["--cache-dir=a"], ["--cache-dir=b"], id="cache"),
        pytest.param([], ["--constraint", "consumer.txt"], id="constraint-file"),
        pytest.param(
            ["--index-url", "https://user@a.invalid/"], ["--index-url", "https://b.invalid/"], id="index-auth"
        ),
    ],
)
def test_remote_replay_requires_matching_transport(source: list[str], consumer: list[str]) -> None:
    with pytest.raises(PipxError, match="matching installer transport settings"):
        check_replay_wheel_transport("https://example.invalid/plugin.whl", source, consumer)
    check_replay_wheel_transport("file:///local.whl", source, consumer)
    check_replay_wheel_transport("https://example.invalid/plugin.whl", source, [*source, "--no-compile"])


@pytest.mark.usefixtures("pipx_temp_env")
@pytest.mark.parametrize(
    ("name", "url", "message"),
    [
        pytest.param("plugin", "file:///plugin.tar.gz", "not a wheel", id="archive"),
        pytest.param("another", "file:///plugin-1-py3-none-any.whl", "does not identify", id="name"),
        pytest.param("plugin", "file:///plugin-1-py3-none-any.whl#sha256=invalid", "SHA-256 fragment", id="hash"),
        pytest.param("plugin", "file:///plugin-1-py3-none-any%2Fdata.whl", "Invalid wheel filename", id="filename"),
        pytest.param("plugin", "file:///missing/plugin-1-py3-none-any.whl", "Cannot stage", id="missing"),
    ],
)
def test_direct_wheel_rejects_invalid_sources(name: str, url: str, message: str, tmp_path: Path) -> None:
    with pytest.raises(PipxError, match=message):
        materialize_replay_wheel(Venv(CTX.venvs / "tool"), name, url, [], tmp_path)


@pytest.mark.usefixtures("pipx_temp_env")
def test_uv_declines_transferring_a_private_remote_url(tmp_path: Path) -> None:
    assert not run_pipx_cli(["install", "--backend", "uv", str(write_wheel(tmp_path, "tool", "1"))])
    with pytest.raises(PipxError, match="Supply a local wheel"):
        materialize_replay_wheel(
            Venv(CTX.venvs / "tool"),
            "plugin",
            f"https://user@example.invalid/plugin-1-py3-none-any.whl#sha256={'0' * 64}",
            [],
            tmp_path,
        )


@pytest.mark.usefixtures("pipx_temp_env")
def test_pip_replay_refuses_different_download_transport(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    pipx_local_pypiserver: str,
    package_cache_dir: Path,
) -> None:
    assert not run_pipx_cli(["install", "--backend", "pip", str(write_wheel(tmp_path, "tool", "1"))])
    config = tmp_path / "pip.conf"
    config.write_text("[install]\ntimeout = 5\n[download]\ntimeout = 6\n", encoding="utf-8")
    monkeypatch.setenv("PIP_CONFIG_FILE", str(config))
    wheel = next(package_cache_dir.glob("pycowsay-*.whl"))
    with pytest.raises(PipxError, match="pip install and download settings"):
        materialize_replay_wheel(
            Venv(CTX.venvs / "tool"),
            "pycowsay",
            f"{pipx_local_pypiserver.removesuffix('simple/')}packages/{wheel.name}",
            [],
            tmp_path,
        )


@pytest.mark.usefixtures("pipx_temp_env")
def test_pip_replay_rejects_requirements_added_by_config(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    assert not run_pipx_cli(["install", "--backend", "pip", str(write_wheel(tmp_path, "tool", "1"))])
    monkeypatch.setenv("PIP_REQUIREMENT", str(tmp_path / "requirements.txt"))
    with pytest.raises(PipxError, match="pip install and download settings"):
        select_replay_wheel(Venv(CTX.venvs / "tool"), "plugin", ["--no-index"], None, tmp_path)


@pytest.mark.usefixtures("pipx_temp_env")
def test_uv_consumes_anonymous_wheel_with_a_different_index(
    tmp_path: Path, pipx_local_pypiserver: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    assert not run_pipx_cli(["install", "--backend", "uv", str(write_wheel(tmp_path, "tool", "1"))])
    monkeypatch.setenv("NO_PROXY", "127.0.0.1,localhost")
    origin = ["--index-url", pipx_local_pypiserver]
    consumer = ["--index-url", pipx_local_pypiserver.replace("127.0.0.1", "localhost")]
    venv = Venv(CTX.venvs / "tool")
    selected = select_replay_wheel(venv, "pycowsay", origin, None, tmp_path, preferred_version="0.0.0.2")
    check_replay_wheel_transport(selected, origin, consumer)
    venv.backend.install(
        venv_root=venv.root,
        venv_python=venv.installer_python,
        requirements=[f"pycowsay @ {selected}"],
        pip_args=consumer,
        no_deps=True,
        verbose=False,
    )
    assert venv.has_package("pycowsay")
    monkeypatch.setenv("UV_INDEX_PRIVATE_USERNAME", "user")
    with pytest.raises(PipxError, match="matching installer transport settings"):
        check_replay_wheel_transport(selected, origin, consumer)


@pytest.mark.parametrize(
    "config",
    [
        pytest.param("[pip]\nkeyring-provider = 'subprocess'\n", id="keyring"),
        pytest.param(
            "[[index]]\nname = 'internal'\nurl = 'https://example.invalid/simple'\nauthenticate = 'always'\n",
            id="index-auth",
        ),
    ],
)
@pytest.mark.usefixtures("pipx_temp_env")
def test_uv_config_prevents_transferring_between_index_profiles(config: str) -> None:
    CTX.home.mkdir(parents=True, exist_ok=True)
    (CTX.home / "pyproject.toml").write_text('[project]\nname = "config-test"\nversion = "1"\n', encoding="utf-8")
    (CTX.home / "uv.toml").write_text(config, encoding="utf-8")
    with pytest.raises(PipxError, match="matching installer transport settings"):
        check_replay_wheel_transport(
            "https://example.invalid/plugin.whl",
            ["--index-url", "http://localhost:9100/simple"],
            ["--index-url", "http://localhost:9101/simple"],
        )


@pytest.mark.parametrize(
    ("args", "env"),
    [
        pytest.param(["--keyring-provider=subprocess"], {}, id="cli-keyring"),
        pytest.param([], {"UV_CONFIG_FILE": "private.toml"}, id="env-config"),
        pytest.param([], {"UV_INDEX": "internal"}, id="named-index"),
        pytest.param([], {"UV_DEFAULT_INDEX": "https://user@example.invalid"}, id="env-auth"),
    ],
)
def test_uv_transfer_requires_anonymous_effective_indexes(
    args: list[str], env: dict[str, str], monkeypatch: pytest.MonkeyPatch
) -> None:
    for key, value in env.items():
        monkeypatch.setenv(key, value)
    with pytest.raises(PipxError, match="matching installer transport settings"):
        check_replay_wheel_transport(
            "https://example.invalid/plugin.whl",
            ["--index-url", "http://localhost:9100/simple", *args],
            ["--index-url", "http://localhost:9101/simple", *args],
        )


@pytest.mark.usefixtures("pipx_temp_env")
def test_pip_native_selection_keeps_ignore_requires_python(tmp_path: Path, incompatible_plugin_wheel: Path) -> None:
    assert not run_pipx_cli(["install", "--backend", "pip", str(write_wheel(tmp_path, "tool", "1"))])
    venv = Venv(CTX.venvs / "tool")
    options = ["--no-index", "--find-links", str(tmp_path)]
    with pytest.raises(PipxError):
        select_replay_wheel(venv, "plugin", options, None, tmp_path)
    selected = select_replay_wheel(venv, "plugin", [*options, "--ignore-requires-python"], None, tmp_path)
    assert urlsplit(selected).fragment == f"sha256={hashlib.sha256(incompatible_plugin_wheel.read_bytes()).hexdigest()}"


def test_uv_unknown_settings_report_uses_strict_matching(mocker: MockerFixture) -> None:
    mocker.patch(
        "pipx.backends.uv.run_subprocess",
        autospec=True,
        return_value=CompletedProcess(["uv"], 0, stdout="unsupported format", stderr=""),
    )
    assert not UvBackend().uses_default_replay_settings()


@pytest.mark.parametrize("backend", ["pip", "uv"])
@pytest.mark.parametrize(
    ("recorded", "spec", "expected"),
    [
        pytest.param("1", "plugin", "1", id="present"),
        pytest.param("0", "plugin", "2", id="removed"),
        pytest.param("1", "plugin>=2", "2", id="outside-requested-range"),
    ],
)
@pytest.mark.usefixtures("pipx_temp_env")
def test_replay_prefers_available_recorded_version(
    backend: str, recorded: str, spec: str, expected: str, tmp_path: Path, *, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("COLUMNS", "50")
    assert not run_pipx_cli(["install", "--backend", backend, str(write_wheel(tmp_path, "tool", "1"))])
    write_wheel(tmp_path, "plugin", "1")
    write_wheel(tmp_path, "plugin", "2")
    selected = select_replay_wheel(
        Venv(CTX.venvs / "tool"),
        spec,
        ["--no-index", "--find-links", str(tmp_path)],
        None,
        tmp_path,
        preferred_version=recorded,
    )
    assert Path(urlsplit(selected).path).name == f"plugin-{expected}-py3-none-any.whl"


@pytest.fixture
def incompatible_plugin_wheel(tmp_path: Path) -> Path:
    wheel = write_wheel(tmp_path / "source", "plugin", "1")
    restricted = tmp_path / wheel.name
    with ZipFile(wheel) as source, ZipFile(restricted, "w") as output:
        for member in source.namelist():
            data = source.read(member)
            if member.endswith("/METADATA"):
                data += b"Requires-Python: >=999\n"
            output.writestr(member, data)
    return restricted


@pytest.mark.parametrize("backend", ["pip", "uv"])
@pytest.mark.usefixtures("pipx_temp_env")
def test_preference_skips_a_wheel_for_another_python(
    backend: str, tmp_path: Path, incompatible_plugin_wheel: Path
) -> None:
    assert not run_pipx_cli(["install", "--backend", backend, str(write_wheel(tmp_path, "tool", "1"))])
    replacement = write_wheel(incompatible_plugin_wheel.parent, "plugin", "2")
    selected = select_replay_wheel(
        Venv(CTX.venvs / "tool"),
        "plugin",
        ["--no-index", "--find-links", str(replacement.parent)],
        None,
        tmp_path,
        preferred_version="1",
    )
    assert Path(urlsplit(selected).path).name == replacement.name


@pytest.mark.usefixtures("pipx_temp_env")
@pytest.mark.parametrize(
    "error",
    [
        pytest.param(
            "error: No solution found when resolving dependencies\n"
            "  cause: Because there is no version of plugin==1 and you require plugin==1, we can conclude that "
            "your requirements are unsatisfiable.\n  hint: Check the configured index.",
            id="uv-additional-diagnostic",
        ),
        pytest.param("ERROR: The requested file could not be read", id="io"),
        pytest.param(
            "WARNING: access failed\nERROR: unavailable\nERROR: No matching distribution found for plugin===1",
            id="source-access",
        ),
    ],
)
def test_preference_keeps_resolver_errors(error: str, tmp_path: Path, mocker: MockerFixture) -> None:
    assert not run_pipx_cli(["install", "--backend", "pip", str(write_wheel(tmp_path, "tool", "1"))])
    venv = Venv(CTX.venvs / "tool")
    install = mocker.patch.object(
        venv.backend, "install", autospec=True, return_value=CompletedProcess(["pip"], 1, "", error)
    )
    with pytest.raises(PipxError, match="failed"):
        select_replay_wheel(venv, "plugin", ["--no-index"], None, tmp_path, preferred_version="1")
    assert install.call_count == 1


@pytest.mark.usefixtures("pipx_temp_env")
def test_preference_requires_valid_recorded_version(tmp_path: Path) -> None:
    with pytest.raises(PipxError, match="Invalid recorded version"):
        select_replay_wheel(
            Venv(CTX.venvs / "tool"), "plugin", ["--no-index"], None, tmp_path, preferred_version="invalid"
        )


@pytest.mark.usefixtures("pipx_temp_env")
def test_preference_keeps_metadata_errors(tmp_path: Path, mocker: MockerFixture) -> None:
    assert not run_pipx_cli(["install", "--backend", "uv", str(write_wheel(tmp_path, "tool", "1"))])
    write_wheel(tmp_path, "plugin", "1")
    write_wheel(tmp_path, "plugin", "2")
    mocker.patch.object(ZipFile, "namelist", autospec=True, return_value=[])
    with pytest.raises(PipxError, match="no unique distribution metadata"):
        select_replay_wheel(
            Venv(CTX.venvs / "tool"),
            "plugin",
            ["--no-index", "--find-links", str(tmp_path)],
            None,
            tmp_path,
            preferred_version="1",
        )


@pytest.mark.usefixtures("pipx_temp_env")
def test_preferred_wheel_is_released_before_removing_staging(tmp_path: Path) -> None:
    assert not run_pipx_cli(["install", "--backend", "uv", str(write_wheel(tmp_path, "tool", "1"))])
    source = write_wheel(tmp_path, "plugin", "1")
    with TemporaryDirectory(dir=tmp_path) as temporary:
        selected = select_replay_wheel(
            Venv(CTX.venvs / "tool"),
            "plugin",
            ["--no-index", "--find-links", str(source.parent)],
            None,
            Path(temporary),
            preferred_version="1",
        )
        staged = Path(url2pathname(urlsplit(selected).path))
        assert staged.read_bytes() == source.read_bytes()
        staged.unlink()
    assert not Path(temporary).exists()
