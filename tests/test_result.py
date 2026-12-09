from __future__ import annotations

import io
import os
import select
import struct
import sys
from typing import Final

import pytest

from harness import SKIP_IF_WINDOWS
from pipx.result import OutputMessage, OutputStream, render_messages

_LONG_TEXT: Final[str] = " ".join(f"word{index}" for index in range(30))


@SKIP_IF_WINDOWS
@pytest.mark.parametrize(
    ("stream", "redirected"),
    [
        pytest.param(OutputStream.STDOUT, "stderr", id="stdout"),
        pytest.param(OutputStream.STDERR, "stdout", id="stderr"),
    ],
)
def test_render_messages_wraps_to_the_terminal_of_the_stream_written_to(
    monkeypatch: pytest.MonkeyPatch, stream: OutputStream, redirected: str
) -> None:
    import fcntl  # ruff:ignore[import-outside-top-level]  # only available on POSIX
    import pty  # ruff:ignore[import-outside-top-level]  # only available on POSIX
    import termios  # ruff:ignore[import-outside-top-level]  # only available on POSIX

    controller, terminal = pty.openpty()
    fcntl.ioctl(terminal, termios.TIOCSWINSZ, struct.pack("HHHH", 24, 60, 0, 0))
    with (
        os.fdopen(terminal, "w", encoding="utf-8") as screen_writer,
        os.fdopen(controller, "rb", buffering=0) as screen,
    ):
        monkeypatch.setattr(sys, stream.value, screen_writer)
        monkeypatch.setattr(sys, redirected, io.StringIO())
        monkeypatch.setattr(sys, "__stdout__", io.StringIO())
        monkeypatch.delenv("COLUMNS", raising=False)

        render_messages((OutputMessage(text=_LONG_TEXT, stream=stream, wrap_indent="  "),), quiet=0)

        screen_writer.flush()
        drawn = b""
        while select.select([screen], [], [], 0)[0]:
            drawn += screen.read(4096)

    assert drawn.decode().replace("\r\n", "\n").splitlines() == [
        "word0 word1 word2 word3 word4 word5 word6 word7 word8",
        "  word9 word10 word11 word12 word13 word14 word15 word16",
        "  word17 word18 word19 word20 word21 word22 word23 word24",
        "  word25 word26 word27 word28 word29",
    ]
