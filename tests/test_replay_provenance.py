from __future__ import annotations

import base64
import csv
import hashlib
import json
import shutil
import subprocess
import sys
import threading
from dataclasses import dataclass
from functools import partial
from http.server import SimpleHTTPRequestHandler
from pathlib import Path
from socketserver import ThreadingTCPServer
from typing import TYPE_CHECKING, Final

import pytest

from harness import run_pipx_cli, write_wheel
from pipx.paths import CTX
from pipx.replay_provenance import restore_replay_provenance
from pipx.util import PipxError
from pipx.venv import Venv

if TYPE_CHECKING:
    from pytest_mock import MockerFixture


@pytest.fixture
def replayed_wheel(tmp_path: Path, backend: str) -> _Wheel:
    original = write_wheel(tmp_path / "origin", "my_tool", "1")
    stage = tmp_path / "private"
    stage.mkdir()
    wheel = Path(shutil.copy(original, stage))
    bound = f"my-tool @ {wheel.as_uri()}#sha256={hashlib.sha256(wheel.read_bytes()).hexdigest()}"
    assert not run_pipx_cli(["install", "--backend", backend, bound])
    return _Wheel(venv=Venv(CTX.venvs / "my-tool"), original=original, bound=bound)


@dataclass(frozen=True, slots=True, kw_only=True)
class _Wheel:
    venv: Venv
    original: Path
    bound: str

    @property
    def direct(self) -> Path:
        return next(self.venv.site_packages[0].glob("*.dist-info/direct_url.json"))


pytestmark: Final[pytest.MarkDecorator] = pytest.mark.usefixtures("pipx_temp_env")


@pytest.mark.parametrize("backend", ["pip", "uv"])
@pytest.mark.parametrize(
    "spec",
    [
        pytest.param("my-tool==1", id="named"),
        pytest.param("{path}", id="wheel-path"),
        pytest.param("my-tool @ {uri}", id="wheel-url"),
    ],
)
def test_replay_freeze_uses_the_original_source(replayed_wheel: _Wheel, spec: str) -> None:
    venv, original, bound = replayed_wheel.venv, replayed_wheel.original, replayed_wheel.bound
    restore_replay_provenance(venv, "my-tool", spec.format(path=original, uri=original.as_uri()), bound)

    (original.parent.parent / "private" / original.name).unlink()
    output = subprocess.check_output(
        [sys.executable, "-m", "pip", "freeze", "--path", str(venv.site_packages[0])], text=True
    )
    digest = hashlib.sha256(original.read_bytes()).hexdigest()
    expected = {
        "my-tool==1": "my_tool==1",
        "{path}": f"my_tool @ {original.as_uri()}#sha256={digest}",
        "my-tool @ {uri}": f"my_tool @ {original.as_uri()}#sha256={digest}",
    }
    assert output.strip() == expected[spec]


@pytest.mark.parametrize("backend", ["pip", "uv"])
def test_replay_records_the_hash_and_size_of_updated_provenance(replayed_wheel: _Wheel) -> None:
    venv, original, bound = replayed_wheel.venv, replayed_wheel.original, replayed_wheel.bound
    restore_replay_provenance(venv, "my-tool", str(original), bound)

    direct: Final[Path] = next(venv.site_packages[0].glob("*.dist-info/direct_url.json"))
    with direct.with_name("RECORD").open(encoding="utf-8", newline="") as record:
        rows = {path: (digest, size) for path, digest, size in csv.reader(record)}
    content = direct.read_bytes()
    digest = base64.urlsafe_b64encode(hashlib.sha256(content).digest()).rstrip(b"=").decode("ascii")
    assert rows[f"{direct.parent.name}/direct_url.json"] == (f"sha256={digest}", str(len(content)))
    assert json.loads(content)["archive_info"]["hashes"] == {
        "sha256": hashlib.sha256(original.read_bytes()).hexdigest()
    }


@pytest.mark.parametrize("backend", ["pip"])
@pytest.mark.parametrize(
    "bound",
    [
        pytest.param("{original}", id="unchanged"),
        pytest.param("{uri}", id="unbound"),
        pytest.param("{different}", id="other-archive"),
    ],
)
def test_replay_leaves_existing_provenance_intact(replayed_wheel: _Wheel, bound: str) -> None:
    direct = replayed_wheel.direct
    original = direct.read_bytes()
    selected = bound.format(
        original=str(replayed_wheel.original),
        uri=f"my-tool @ {replayed_wheel.original.as_uri()}",
        different=replayed_wheel.bound.replace("/private/", "/another/"),
    )
    restore_replay_provenance(replayed_wheel.venv, "my-tool", str(replayed_wheel.original), selected)

    assert direct.read_bytes() == original


@pytest.mark.parametrize("backend", ["pip", "uv"])
def test_matching_durable_wheel_does_not_rewrite_installer_records(replayed_wheel: _Wheel) -> None:
    direct = replayed_wheel.direct
    record = direct.with_name("RECORD")
    original = replayed_wheel.bound.partition(" @ ")[2].partition("#")[0]
    before = (direct.read_bytes(), direct.stat().st_ino, record.read_bytes(), record.stat().st_ino)

    assert restore_replay_provenance(replayed_wheel.venv, "my-tool", original, replayed_wheel.bound)

    assert (direct.read_bytes(), direct.stat().st_ino, record.read_bytes(), record.stat().st_ino) == before


@pytest.mark.parametrize("backend", ["pip"])
def test_repeated_replay_keeps_registry_provenance(replayed_wheel: _Wheel) -> None:
    direct = replayed_wheel.direct
    restore_replay_provenance(replayed_wheel.venv, "my-tool", "my-tool", replayed_wheel.bound)
    restore_replay_provenance(replayed_wheel.venv, "my-tool", "my-tool", replayed_wheel.bound)

    assert not direct.exists()
    assert "direct_url.json" not in direct.with_name("RECORD").read_text(encoding="utf-8")


@pytest.mark.parametrize("backend", ["pip"])
def test_replay_keeps_directory_provenance(replayed_wheel: _Wheel) -> None:
    direct = replayed_wheel.direct
    data = json.dumps({"url": replayed_wheel.original.parent.as_uri(), "dir_info": {"editable": True}})
    direct.write_text(data, encoding="utf-8")
    restore_replay_provenance(replayed_wheel.venv, "my-tool", "my-tool", replayed_wheel.bound)

    assert direct.read_text(encoding="utf-8") == data


@pytest.mark.parametrize("backend", ["pip"])
def test_replay_refuses_credentialed_original_wheel(replayed_wheel: _Wheel) -> None:
    with pytest.raises(PipxError, match="wheel URL without embedded credentials"):
        restore_replay_provenance(
            replayed_wheel.venv,
            "my-tool",
            "my-tool @ https://user@example.invalid/my_tool-1-py3-none-any.whl",
            replayed_wheel.bound,
        )


@pytest.mark.parametrize("backend", ["pip"])
def test_replay_keeps_the_record_when_provenance_cannot_be_replaced(
    replayed_wheel: _Wheel, mocker: MockerFixture
) -> None:
    direct = replayed_wheel.direct
    record = direct.with_name("RECORD")
    before = (record.read_bytes(), direct.read_bytes())
    mocker.patch.object(Path, "unlink", autospec=True, side_effect=[None, PermissionError("read only"), None])
    with pytest.raises(PipxError, match="Cannot restore the original package source"):
        restore_replay_provenance(replayed_wheel.venv, "my-tool", "my-tool", replayed_wheel.bound)

    assert (record.read_bytes(), direct.read_bytes()) == before


@pytest.mark.parametrize("backend", ["pip"])
def test_replay_preserves_cached_wheel_metadata(replayed_wheel: _Wheel, tmp_path: Path) -> None:
    direct = replayed_wheel.direct
    record = direct.with_name("RECORD")
    original = (direct.read_bytes(), record.read_bytes())
    cached_direct, cached_record = tmp_path / direct.name, tmp_path / record.name
    cached_direct.hardlink_to(direct)
    cached_record.hardlink_to(record)

    restore_replay_provenance(replayed_wheel.venv, "my-tool", str(replayed_wheel.original), replayed_wheel.bound)

    assert json.loads(direct.read_bytes())["url"] == replayed_wheel.original.as_uri()
    assert record.read_bytes() != original[1]
    assert (cached_direct.read_bytes(), cached_record.read_bytes()) == original


@pytest.mark.parametrize("backend", ["pip"])
@pytest.mark.parametrize(("filename", "invalid"), [("direct_url.json", b"{"), ("RECORD", b'"')])
def test_replay_reports_invalid_distribution_metadata(replayed_wheel: _Wheel, filename: str, invalid: bytes) -> None:
    direct = replayed_wheel.direct
    direct.with_name(filename).write_bytes(invalid)
    record = direct.with_name("RECORD")
    original = (direct.read_bytes(), record.read_bytes())

    with pytest.raises(PipxError, match="Cannot restore the original package source for my-tool"):
        restore_replay_provenance(replayed_wheel.venv, "my-tool", "my-tool", replayed_wheel.bound)

    assert (direct.read_bytes(), record.read_bytes()) == original


@pytest.mark.parametrize("backend", ["pip"])
def test_replay_refuses_a_nonregular_record(replayed_wheel: _Wheel) -> None:
    record = replayed_wheel.direct.with_name("RECORD")
    record.unlink()
    record.mkdir()

    with pytest.raises(PipxError, match="RECORD is not a regular metadata file"):
        restore_replay_provenance(replayed_wheel.venv, "my-tool", "my-tool", replayed_wheel.bound)


@pytest.mark.parametrize("backend", ["pip"])
def test_replay_refuses_a_linked_distribution_directory(replayed_wheel: _Wheel) -> None:
    directory = replayed_wheel.direct.parent
    directory.symlink_to(directory.rename(directory.with_name("saved-metadata")), target_is_directory=True)
    with pytest.raises(PipxError, match="outside the installed distribution directory"):
        restore_replay_provenance(replayed_wheel.venv, "my-tool", "my-tool", replayed_wheel.bound)


@pytest.mark.parametrize("backend", ["pip", "uv"])
def test_replay_restores_registry_provenance_for_a_remote_wheel(backend: str, tmp_path: Path) -> None:
    wheel = write_wheel(tmp_path, "my_tool", "1")
    with ThreadingTCPServer(("127.0.0.1", 0), partial(SimpleHTTPRequestHandler, directory=str(tmp_path))) as server:
        threading.Thread(target=server.serve_forever, daemon=True).start()
        try:
            url = f"http://127.0.0.1:{server.server_address[1]}/{wheel.name}"
            bound = f"my-tool @ {url}#sha256={hashlib.sha256(wheel.read_bytes()).hexdigest()}"
            assert not run_pipx_cli(["install", "--backend", backend, bound])
        finally:
            server.shutdown()
    venv = Venv(CTX.venvs / "my-tool")
    restore_replay_provenance(venv, "my-tool", "my-tool", bound)

    assert (
        subprocess.check_output(
            [sys.executable, "-m", "pip", "freeze", "--path", str(venv.site_packages[0])], text=True
        ).strip()
        == "my_tool==1"
    )


@pytest.mark.parametrize("backend", ["pip"])
def test_replay_leaves_script_provenance_to_the_script_installer(replayed_wheel: _Wheel) -> None:
    direct = replayed_wheel.direct
    original = direct.read_bytes()
    restore_replay_provenance(
        replayed_wheel.venv, "my-tool", "https://example.invalid/my-tool.py", replayed_wheel.bound
    )

    assert direct.read_bytes() == original
