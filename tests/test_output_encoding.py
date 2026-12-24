from __future__ import annotations

import io
import sys
from typing import TYPE_CHECKING

import pytest

from harness import run_pipx_cli
from pipx import paths

if TYPE_CHECKING:
    from pathlib import Path


def test_redirected_output_prints_a_path_outside_the_code_page(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    stream = _cp1252_stream()
    monkeypatch.setattr(sys, "stdout", stream)
    monkeypatch.setattr(sys, "stderr", _cp1252_stream())
    # A user folder named "Łukasz": the Windows ANSI code page 1252 cannot encode the Ł.
    monkeypatch.setattr(paths, "OVERRIDE_PIPX_HOME", tmp_path / "\u0141ukasz")
    paths.CTX.make_local()

    with pytest.raises(UnicodeEncodeError):  # what a redirected stream raised before the fix
        stream.write("\u0141")

    assert not run_pipx_cli(["environment", "--value", "PIPX_HOME"])
    stream.flush()

    assert b"ukasz" in stream.buffer.getvalue()


def _cp1252_stream() -> io.TextIOWrapper:
    return io.TextIOWrapper(io.BytesIO(), encoding="cp1252", errors="strict")


def test_stream_that_cannot_be_reconfigured_is_left_alone(monkeypatch: pytest.MonkeyPatch) -> None:
    bare = _Bare()
    monkeypatch.setattr(sys, "stdout", bare)
    monkeypatch.setattr(sys, "stderr", bare)

    assert not run_pipx_cli(["environment", "--value", "PIPX_HOME"])

    assert sys.stdout is bare


class _Bare:
    # A stream the caller replaced that has no ``reconfigure``, only the methods pipx reaches for.
    @staticmethod
    def write(text: str) -> int:
        return len(text)

    @staticmethod
    def flush() -> None:
        return None

    @staticmethod
    def isatty() -> bool:
        return False


def test_detached_stream_does_not_stop_the_command(monkeypatch: pytest.MonkeyPatch) -> None:
    detached = _cp1252_stream()
    detached.detach()  # a caller that detached the stream leaves reconfigure raising ValueError
    monkeypatch.setattr(sys, "stdout", _cp1252_stream())
    monkeypatch.setattr(sys, "stderr", detached)

    assert not run_pipx_cli(["environment", "--value", "PIPX_HOME"])
