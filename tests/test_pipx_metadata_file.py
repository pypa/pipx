from __future__ import annotations

import codecs
import json
import operator
import os
import shutil
import stat
import sys
from dataclasses import replace
from pathlib import Path
from typing import TYPE_CHECKING, Final, cast

import pytest

from harness import (
    LEGACY_MAIN_PACKAGE,
    ONLY_LINUX,
    SKIP_IF_WINDOWS,
    LegacyMetadata,
    assert_package_metadata,
    create_package_info_ref,
    own_primary_group,
    run_pipx_cli,
)
from package_info import PKG
from pipx import pipx_metadata_file
from pipx.backends import UV
from pipx.commands.transaction import recover_reinstall
from pipx.constants import PIPX_SHARED_PTH
from pipx.options import ExposureOptions
from pipx.paths import CTX
from pipx.pipx_metadata_file import (
    PIPX_INFO_FILENAME,
    JsonEncoderHandlesPath,
    PackageInfo,
    PackageResources,
    PipxMetadata,
    load_spec_file,
)
from pipx.redact import redact_url_credentials
from pipx.util import PipxError
from pipx.venv import Venv

if TYPE_CHECKING:
    from collections.abc import Callable

    from pytest_mock import MockerFixture

    from pipx.result import JsonValue

_MAIN_PACKAGE: Final[PackageInfo] = PackageInfo(
    package="test_package",
    package_or_url="test_package_url",
    pip_args=[],
    exposure=ExposureOptions(),
    resources=PackageResources(
        apps=["testapp"],
        app_paths=[Path("/usr/bin")],
        apps_of_dependencies=["dep1"],
        app_paths_of_dependencies={"dep1": [Path("bin")]},
        man_pages=[str(Path("man1/testapp.1"))],
        man_pages_of_dependencies=[str(Path("man1/dep1.1"))],
        man_paths_of_dependencies={"dep1": [Path("man1/dep1.1")]},
    ),
    package_version="0.1.2",
    expected_apps=["testapp"],
)
_INJECTED_PACKAGE: Final[PackageInfo] = PackageInfo(
    package="inj_package",
    package_or_url="inj_package_url",
    pip_args=["-e"],
    exposure=ExposureOptions(),
    resources=PackageResources(
        apps=["injapp"],
        app_paths=[Path("/usr/bin")],
        apps_of_dependencies=["dep2"],
        app_paths_of_dependencies={"dep2": [Path("bin")]},
        man_pages=[str(Path("man1/injapp.1"))],
        man_pages_of_dependencies=[str(Path("man1/dep2.1"))],
        man_paths_of_dependencies={"dep2": [Path("man1/dep2.1")]},
    ),
    package_version="6.7.8",
)


@pytest.fixture
def venv_dir(tmp_path: Path) -> Path:
    (venv := tmp_path / "venv").mkdir()
    return venv


@pytest.fixture
def payload(venv_dir: Path) -> dict[str, JsonValue]:
    metadata: Final[PipxMetadata] = PipxMetadata(venv_dir, read=False)
    metadata.main_package = _MAIN_PACKAGE
    return metadata.to_dict()


@pytest.fixture
def read_payload(venv_dir: Path) -> Callable[[dict[str, JsonValue]], PipxMetadata]:
    def read(payload: dict[str, JsonValue]) -> PipxMetadata:
        (venv_dir / PIPX_INFO_FILENAME).write_text(json.dumps(payload, cls=JsonEncoderHandlesPath), encoding="utf-8")
        return PipxMetadata(venv_dir)

    return read


def test_json_encoder_rejects_unsupported_value() -> None:
    with pytest.raises(TypeError, match=r"complex.*not JSON serializable"):
        json.dumps(1j, cls=JsonEncoderHandlesPath)


def test_pipx_metadata_file_create(venv_dir: Path) -> None:
    pipx_metadata: Final[PipxMetadata] = PipxMetadata(venv_dir)
    pipx_metadata.main_package = _MAIN_PACKAGE
    pipx_metadata.environment = "test-package"
    pipx_metadata.python_version = "3.4.5"
    pipx_metadata.source_interpreter = Path(sys.executable)
    pipx_metadata.venv_args = ["--system-site-packages"]
    pipx_metadata.injected_packages = {"inj_package": _INJECTED_PACKAGE}
    pipx_metadata.exposure_enabled = False
    pipx_metadata.write()
    recorded = operator.attrgetter(
        "venv_dir",
        "environment",
        "main_package",
        "python_version",
        "venv_args",
        "injected_packages",
        "exposure_enabled",
    )

    assert recorded(PipxMetadata(venv_dir)) == recorded(pipx_metadata)


def test_pipx_metadata_file_defaults_exposure_for_version_0_6(
    payload: dict[str, JsonValue], read_payload: Callable[[dict[str, JsonValue]], PipxMetadata]
) -> None:
    payload["pipx_metadata_version"] = "0.6"
    payload.pop("exposure_enabled")

    assert read_payload(payload).exposure_enabled is True


def test_pipx_metadata_file_defaults_expected_apps_from_version_0_7(
    payload: dict[str, JsonValue], read_payload: Callable[[dict[str, JsonValue]], PipxMetadata]
) -> None:
    payload["pipx_metadata_version"] = "0.7"
    _main_package(payload).pop("expected_apps")

    assert read_payload(payload).main_package.expected_apps == []


def _main_package(payload: dict[str, JsonValue]) -> dict[str, JsonValue]:
    return cast("dict[str, JsonValue]", payload["main_package"])


def test_pipx_metadata_file_defaults_lock_file_from_version_0_8(
    payload: dict[str, JsonValue], read_payload: Callable[[dict[str, JsonValue]], PipxMetadata]
) -> None:
    payload["pipx_metadata_version"] = "0.8"
    _main_package(payload).pop("lock_file")

    assert read_payload(payload).main_package.lock_file is None


def test_pipx_metadata_file_defaults_environment_from_version_0_8(
    payload: dict[str, JsonValue], read_payload: Callable[[dict[str, JsonValue]], PipxMetadata]
) -> None:
    payload["pipx_metadata_version"] = "0.8"
    payload.pop("environment")

    assert read_payload(payload).environment is None


def test_pipx_metadata_file_defaults_included_apps_from_version_0_9(
    payload: dict[str, JsonValue], read_payload: Callable[[dict[str, JsonValue]], PipxMetadata]
) -> None:
    payload["pipx_metadata_version"] = "0.9"
    _main_package(payload).pop("include_resources_from")

    assert read_payload(payload).main_package.exposure.include_resources_from == []


def test_pipx_metadata_file_migrates_include_apps_from(
    payload: dict[str, JsonValue], read_payload: Callable[[dict[str, JsonValue]], PipxMetadata]
) -> None:
    _main_package(payload).pop("include_resources_from")
    _main_package(payload)["include_apps_from"] = ["numpy"]

    assert read_payload(payload).main_package.exposure.include_resources_from == ["numpy"]


def test_pipx_metadata_file_keys_injected_package_by_name(
    payload: dict[str, JsonValue], read_payload: Callable[[dict[str, JsonValue]], PipxMetadata]
) -> None:
    _main_package(payload)["suffix"] = "@1"
    payload["injected_packages"] = {
        "inj_package@1": replace(_INJECTED_PACKAGE, exposure=ExposureOptions(suffix="@1")).to_dict()
    }

    assert list(read_payload(payload).injected_packages) == ["inj_package"]


def test_pipx_metadata_file_preserves_unknown_preinstalls_from_version_0_12(
    payload: dict[str, JsonValue], read_payload: Callable[[dict[str, JsonValue]], PipxMetadata]
) -> None:
    payload["pipx_metadata_version"] = "0.12"
    _main_package(payload).pop("preinstall_packages")

    package = read_payload(payload).main_package
    assert (package.preinstall_packages, "preinstall_packages" in package.to_dict()) == (None, False)


def test_pipx_metadata_file_defaults_cooldown_from_version_0_10(
    payload: dict[str, JsonValue], read_payload: Callable[[dict[str, JsonValue]], PipxMetadata]
) -> None:
    payload["pipx_metadata_version"] = "0.10"
    _main_package(payload).pop("cooldown_days")

    assert read_payload(payload).main_package.cooldown_days is None


def test_pipx_metadata_file_keeps_only_recordable_venv_args(
    tmp_path: Path, payload: dict[str, JsonValue], read_payload: Callable[[dict[str, JsonValue]], PipxMetadata]
) -> None:
    payload["venv_args"] = ["--clear", str(tmp_path / "other"), "--system-site-packages"]

    assert read_payload(payload).venv_args == ["--system-site-packages"]


def test_pipx_metadata_file_keeps_empty_recorded_path(
    payload: dict[str, JsonValue], read_payload: Callable[[dict[str, JsonValue]], PipxMetadata]
) -> None:
    _main_package(payload)["pip_args"] = ["--find-links="]

    assert read_payload(payload).main_package.pip_args == ["--find-links="]


def test_pipx_metadata_file_warns_about_ignored_venv_args(
    payload: dict[str, JsonValue],
    read_payload: Callable[[dict[str, JsonValue]], PipxMetadata],
    caplog: pytest.LogCaptureFixture,
) -> None:
    payload["venv_args"] = ["--clear", "other"]

    read_payload(payload)

    assert "venv: ignoring recorded venv arguments --clear other" in caplog.text


def test_pipx_metadata_file_reads_unknown_backend_as_pip(
    payload: dict[str, JsonValue],
    read_payload: Callable[[dict[str, JsonValue]], PipxMetadata],
    caplog: pytest.LogCaptureFixture,
) -> None:
    payload["backend"] = "conda"

    assert (
        read_payload(payload).backend,
        "venv: ignoring unknown recorded backend 'conda'; treating as 'pip'." in caplog.text,
    ) == ("pip", True)


def test_metadata_round_trip_includes_backend(tmp_path: Path) -> None:
    (venv_dir := tmp_path / "venv").mkdir()
    metadata: Final[PipxMetadata] = pipx_metadata_file.PipxMetadata(venv_dir, read=False)
    metadata.main_package = pipx_metadata_file.PackageInfo(
        package="demo",
        package_or_url="demo",
        pip_args=[],
        exposure=ExposureOptions(),
        resources=PackageResources(
            apps=["demo"], app_paths=[Path("demo")], apps_of_dependencies=[], app_paths_of_dependencies={}
        ),
        package_version="1.0",
    )
    metadata.python_version = "3.12"
    metadata.backend = "uv"

    metadata.write()

    assert (
        json.loads((venv_dir / pipx_metadata_file.PIPX_INFO_FILENAME).read_text())["backend"],
        pipx_metadata_file.PipxMetadata(venv_dir).backend,
    ) == ("uv", "uv")


def test_metadata_version_order_for_shared_libs(tmp_path: Path) -> None:
    venv_dir: Final[Path] = tmp_path / "venv"
    (site_packages := venv_dir / "lib/python/site-packages").mkdir(parents=True)
    (site_packages / PIPX_SHARED_PTH).touch()
    venv: Final[Venv] = Venv(venv_dir)
    venv.pipx_metadata.read_metadata_version = "0.10"
    venv.pipx_metadata.backend = UV

    assert venv.uses_shared_libs is False


def test_legacy_metadata_defaults_to_pip(tmp_path: Path) -> None:
    (venv_dir := tmp_path / "venv").mkdir()
    legacy_payload: Final[LegacyMetadata] = {
        "main_package": LEGACY_MAIN_PACKAGE,
        "python_version": "3.12",
        "source_interpreter": None,
        "venv_args": [],
        "injected_packages": {},
        "pipx_metadata_version": "0.5",
    }
    (venv_dir / pipx_metadata_file.PIPX_INFO_FILENAME).write_text(json.dumps(legacy_payload))

    assert pipx_metadata_file.PipxMetadata(venv_dir).backend == "pip"


@pytest.mark.parametrize(
    "test_package",
    [
        pytest.param(replace(_MAIN_PACKAGE, exposure=ExposureOptions(include_apps=False)), id="without-apps"),
        pytest.param(replace(_MAIN_PACKAGE, package=None), id="without-package"),
        pytest.param(replace(_MAIN_PACKAGE, package_or_url=None), id="without-package-or-url"),
    ],
)
def test_pipx_metadata_file_validation(venv_dir: Path, test_package: PackageInfo) -> None:
    pipx_metadata: Final[PipxMetadata] = PipxMetadata(venv_dir)
    pipx_metadata.main_package = test_package

    with pytest.raises(PipxError, match="PipxMetadata is corrupt"):
        pipx_metadata.write()


def test_write_preserves_existing_metadata_after_os_error(venv_dir: Path, mocker: MockerFixture) -> None:
    metadata_path: Final[Path] = venv_dir / PIPX_INFO_FILENAME
    previous_metadata: Final[str] = '{"existing": true}'
    metadata_path.write_text(previous_metadata, encoding="utf-8")
    metadata: Final[PipxMetadata] = PipxMetadata(venv_dir, read=False)
    metadata.main_package = _MAIN_PACKAGE
    mocker.patch.object(Path, "replace", side_effect=OSError("disk full"), autospec=True)

    with pytest.raises(PipxError, match=f"Unable to write {PIPX_INFO_FILENAME}"):
        metadata.write()

    assert (metadata_path.read_text(encoding="utf-8"), sorted(path.name for path in venv_dir.iterdir())) == (
        previous_metadata,
        [PIPX_INFO_FILENAME],
    )


def test_optional_metadata_write_warns_when_the_destination_is_busy(
    venv_dir: Path, caplog: pytest.LogCaptureFixture
) -> None:
    metadata: Final[PipxMetadata] = PipxMetadata(venv_dir, read=False)
    metadata.main_package = _MAIN_PACKAGE
    (venv_dir / PIPX_INFO_FILENAME).mkdir()

    metadata.write(raise_on_error=False)

    assert f"Unable to write {PIPX_INFO_FILENAME} for {venv_dir.name}" in caplog.text


@pytest.mark.parametrize(
    "change",
    [
        pytest.param(lambda path: path.write_bytes(b'{"a": 1}'), id="replaced"),
        pytest.param(Path.unlink, id="removed"),
    ],
)
def test_preserved_restores_the_record(tmp_path: Path, change: Callable[[Path], int | None]) -> None:
    (metadata_path := tmp_path / PIPX_INFO_FILENAME).write_bytes(b"{}")

    with PipxMetadata(tmp_path, read=False).preserved():
        change(metadata_path)

    assert {path.name: path.read_bytes() for path in tmp_path.iterdir()} == {PIPX_INFO_FILENAME: b"{}"}


def test_preserved_removes_a_record_the_block_created(tmp_path: Path) -> None:
    with PipxMetadata(tmp_path, read=False).preserved():
        (tmp_path / PIPX_INFO_FILENAME).write_bytes(b"{}")

    assert list(tmp_path.iterdir()) == []


@pytest.mark.usefixtures("pipx_temp_env")
def test_recover_saved_metadata_after_a_failed_restore() -> None:
    root: Final[Path] = CTX.venvs / "example"
    root.mkdir(parents=True)
    metadata: Final[PipxMetadata] = PipxMetadata(root, read=False)
    metadata.main_package = _MAIN_PACKAGE
    metadata.write()
    record: Final[Path] = root / PIPX_INFO_FILENAME
    original: Final[bytes] = record.read_bytes()

    def make_record_unwritable() -> None:
        with metadata.preserved():
            record.unlink()
            record.mkdir()

    with pytest.raises(PipxError, match="Unable to write"):
        make_record_unwritable()

    assert PipxMetadata(root).main_package.package_or_url == _MAIN_PACKAGE.package_or_url
    record.rmdir()
    recover_reinstall(root)
    assert record.read_bytes() == original


@pytest.mark.usefixtures("pipx_temp_env")
def test_nested_installers_share_the_saved_record() -> None:
    root: Final[Path] = CTX.venvs / "example"
    root.mkdir(parents=True)
    metadata: Final[PipxMetadata] = PipxMetadata(root, read=False)
    metadata.main_package = _MAIN_PACKAGE
    metadata.write()
    record: Final[Path] = root / PIPX_INFO_FILENAME
    original: Final[bytes] = record.read_bytes()
    with metadata.preserved():
        record.unlink()
        with metadata.preserved():
            assert PipxMetadata(root).main_package.package == _MAIN_PACKAGE.package
        assert record.read_bytes() == original
        record.unlink()

    assert record.read_bytes() == original


@pytest.mark.usefixtures("pipx_temp_env")
def test_recovery_is_scoped_to_the_managed_store(tmp_path: Path) -> None:
    managed: Final[Path] = CTX.venvs / "example"
    managed.mkdir(parents=True)
    (managed / PIPX_INFO_FILENAME).write_bytes(b"current")
    (CTX.venvs / ".example.txn").write_bytes(b"previous")
    outside: Final[Path] = shutil.copytree(CTX.venvs, tmp_path / "outside") / "example"

    PipxMetadata(outside, read=False).recover()
    PipxMetadata(managed, read=False).recover()

    assert (
        (outside / PIPX_INFO_FILENAME).read_bytes(),
        (managed / PIPX_INFO_FILENAME).read_bytes(),
        (outside.parent / ".example.txn").is_file(),
        (managed.parent / ".example.txn").exists(),
    ) == (b"current", b"previous", True, False)


@pytest.mark.usefixtures("pipx_temp_env")
def test_recover_refuses_an_invalid_checkpoint() -> None:
    root: Final[Path] = CTX.venvs / "example"
    root.mkdir(parents=True)
    (CTX.venvs / ".example.txn").mkdir()
    with pytest.raises(PipxError, match=r"Expected\s+a\s+regular\s+file"):
        recover_reinstall(root)


@pytest.mark.usefixtures("pipx_temp_env")
def test_recover_reports_a_checkpoint_read_error(mocker: MockerFixture) -> None:
    root: Final[Path] = CTX.venvs / "example"
    root.mkdir(parents=True)
    checkpoint: Final[Path] = CTX.venvs / ".example.txn"
    checkpoint.touch()
    mocker.patch.object(Path, "read_bytes", autospec=True, side_effect=PermissionError("access denied"))
    with pytest.raises(PipxError, match=r"access\s+denied"):
        recover_reinstall(root)
    assert checkpoint.is_file()


@SKIP_IF_WINDOWS
@pytest.mark.usefixtures("pipx_temp_env")
def test_recover_checks_checkpoint_permissions() -> None:
    root: Final[Path] = CTX.venvs / "example"
    root.mkdir(parents=True)
    checkpoint: Final[Path] = CTX.venvs / ".example.txn"
    checkpoint.touch()
    checkpoint.chmod(0o660)
    with pytest.raises(PipxError, match=r"pipx\s+rejected\s+the\s+write\s+permissions"):
        recover_reinstall(root)
    assert checkpoint.is_file()


@SKIP_IF_WINDOWS
@pytest.mark.usefixtures("pipx_temp_env")
def test_preserve_checks_checkpoint_parent() -> None:
    root: Final[Path] = CTX.venvs / "example"
    root.mkdir(parents=True)
    CTX.venvs.chmod(0o770)
    with pytest.raises(PipxError) as error, PipxMetadata(root).preserved():
        pytest.fail("installer started in a writable store")
    assert error.value.raw_message == (
        f"Cannot save pipx metadata for example. pipx rejected the write permissions on {CTX.venvs}. "
        "It checks each path component because a private parent only restricts access through that directory. "
        "Remove group and other write access with "
        f"`chmod g-w,o-w {CTX.venvs}`, or set PIPX_HOME to a directory only you can change."
    )


@ONLY_LINUX
@pytest.mark.usefixtures("pipx_temp_env")
def test_preserve_trusts_a_per_user_group(mocker: MockerFixture) -> None:
    root: Final[Path] = CTX.venvs / "example"
    root.mkdir(parents=True)
    CTX.venvs.chmod(0o770)
    own_primary_group(mocker, CTX.venvs.stat().st_gid)

    with PipxMetadata(root).preserved():
        (root / "installed").touch()

    assert (root / "installed").is_file()


@SKIP_IF_WINDOWS
def test_write_keeps_metadata_owner_only(venv_dir: Path) -> None:
    metadata: Final[PipxMetadata] = PipxMetadata(venv_dir, read=False)
    metadata.main_package = _MAIN_PACKAGE
    previous_umask: Final[int] = os.umask(0o022)
    try:
        metadata.write()
    finally:
        os.umask(previous_umask)

    # pip_args and package_or_url keep index credentials as given
    assert stat.S_IMODE((venv_dir / PIPX_INFO_FILENAME).stat().st_mode) == 0o600


@pytest.mark.usefixtures("pipx_temp_env")
def test_package_install() -> None:
    pipx_venvs_dir: Final[Path] = CTX.home / "venvs"

    assert not run_pipx_cli(["install", PKG["pycowsay"]["spec"]])
    assert (pipx_venvs_dir / "pycowsay" / "pipx_metadata.json").is_file()

    pipx_metadata: Final[PipxMetadata] = PipxMetadata(pipx_venvs_dir / "pycowsay")
    assert_package_metadata(pipx_metadata.main_package, create_package_info_ref("pycowsay", "pycowsay", pipx_venvs_dir))
    assert pipx_metadata.injected_packages == {}


@pytest.mark.usefixtures("pipx_temp_env")
def test_package_inject() -> None:
    pipx_venvs_dir: Final[Path] = CTX.home / "venvs"

    assert not run_pipx_cli(["install", PKG["pycowsay"]["spec"]])
    assert not run_pipx_cli(["inject", "pycowsay", PKG["black"]["spec"]])

    assert (pipx_venvs_dir / "pycowsay" / "pipx_metadata.json").is_file()
    pipx_metadata: Final[PipxMetadata] = PipxMetadata(pipx_venvs_dir / "pycowsay")

    assert pipx_metadata.injected_packages.keys() == {"black"}
    black_package_ref: Final[PackageInfo] = create_package_info_ref(
        "pycowsay", "black", pipx_venvs_dir, include_apps=False
    )
    assert_package_metadata(pipx_metadata.injected_packages["black"], black_package_ref)


def test_pipx_metadata_corrupt_write_logs_without_url_credentials(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    index: Final[str] = "--index-url=https://u:s3cr3ttok@host/simple"
    metadata: Final[PipxMetadata] = PipxMetadata(venv_dir=tmp_path)
    metadata.main_package = replace(_MAIN_PACKAGE, package=None, pip_args=[index])

    with caplog.at_level("DEBUG"), pytest.raises(PipxError, match="PipxMetadata is corrupt"):
        metadata.write()

    assert (redact_url_credentials(index) in caplog.text, "s3cr3ttok" in caplog.text) == (True, False)


@pytest.mark.parametrize(
    ("bom", "encoding", "newline"),
    [
        pytest.param(b"", "utf-8", "\n", id="utf-8"),
        pytest.param(codecs.BOM_UTF8, "utf-8", "\n", id="utf-8-bom"),
        pytest.param(codecs.BOM_UTF16_LE, "utf-16-le", "\r\n", id="utf-16-le-bom-crlf"),
        pytest.param(codecs.BOM_UTF16_BE, "utf-16-be", "\n", id="utf-16-be-bom"),
        pytest.param(codecs.BOM_UTF32_LE, "utf-32-le", "\n", id="utf-32-le-bom"),
        pytest.param(codecs.BOM_UTF32_BE, "utf-32-be", "\n", id="utf-32-be-bom"),
    ],
)
def test_load_spec_file_handles_unicode_encodings(tmp_path: Path, bom: bytes, encoding: str, newline: str) -> None:
    interpreter: Final[Path] = tmp_path / "café" / "python"
    payload = {
        "pipx_spec_version": "0.1",
        "venvs": {"pycowsay": {"metadata": {"source_interpreter": interpreter}}},
    }
    encoded: Final[str] = json.dumps(payload, indent=2, cls=JsonEncoderHandlesPath).replace("\n", newline)
    (spec_file := tmp_path / "pipx.json").write_bytes(bom + encoded.encode(encoding))

    assert load_spec_file(spec_file) == payload
