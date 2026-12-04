from __future__ import annotations

import shutil
import stat
import subprocess
from functools import partial
from itertools import groupby
from typing import TYPE_CHECKING, Final

import pytest

from harness import SKIP_IF_WINDOWS, run_pipx_cli
from pipx.backends.pip import PipBackend, subprocess_post_check_handle_pip_error
from pipx.fanout import fan_out
from pipx.paths import CTX
from pipx.venv import Venv

if TYPE_CHECKING:
    from pathlib import Path


def test_pip_error_logs_of_concurrent_failures_stay_whole(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(CTX, "log_file", tmp_path / "cmd.log")
    tags: Final[str] = "ABCDEFGH"

    def fail(tag: str) -> None:
        output: Final[str] = f"{tag * 79}\n" * 2000
        subprocess_post_check_handle_pip_error(subprocess.CompletedProcess([], 1, output, output), streamed=False)

    fan_out([partial(fail, tag) for tag in tags], sequential=False)

    lines: Final[list[str]] = (tmp_path / "cmd_pip_errors.log").read_text(encoding="utf-8").splitlines()
    blocks: Final[list[str]] = [tag for tag, _ in groupby(line[0] for line in lines if line[:1] in set(tags))]
    assert sorted(blocks) == sorted(tags)


@SKIP_IF_WINDOWS
@pytest.mark.usefixtures("permissive_umask")
def test_pip_error_log_is_owner_only(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(CTX, "log_file", tmp_path / "cmd.log")

    subprocess_post_check_handle_pip_error(subprocess.CompletedProcess([], 1, "out", "err"), streamed=False)

    assert stat.S_IMODE((tmp_path / "cmd_pip_errors.log").stat().st_mode) == 0o600


@SKIP_IF_WINDOWS
@pytest.mark.usefixtures("pipx_temp_env")
def test_pip_install_ignores_an_index_page_unpacked_into_the_environment(
    empty_project_wheel: Path, local_extras_wheel: Path
) -> None:
    assert not run_pipx_cli(["install", "--backend", "pip", str(empty_project_wheel)])
    venv: Final[Venv] = Venv(CTX.venvs / "empty-project")
    page: Final[Path] = venv.root / "http:" / "pipx.invalid" / "simple" / "repeatme"
    page.mkdir(parents=True)
    shutil.copy(local_extras_wheel, page)
    (page / "index.html").write_text(f'<a href="{local_extras_wheel.name}">wheel</a>', encoding="utf-8")

    PipBackend().install(
        venv_root=venv.root,
        venv_python=venv.python_path,
        requirements=["repeatme"],
        pip_args=["--index-url", "http://pipx.invalid/simple", "--retries", "0", "--timeout", "1"],
        log_pip_errors=False,
        verbose=False,
    )

    assert "repeatme" not in venv.list_installed_packages()
