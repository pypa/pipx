from __future__ import annotations

import codecs
import ctypes
import io
import os
import select
import struct
import sys
import threading
import time
from typing import TYPE_CHECKING, Final

import pytest

import pipx.animate
from pipx.animate import (
    CLEAR_LINE,
    EMOJI_ANIMATION_FRAMES,
    NONEMOJI_ANIMATION_FRAMES,
    hide_cursor,
    show_cursor,
)
from pipx.fanout import fan_out

if TYPE_CHECKING:
    from collections.abc import Callable

    from pytest_mock import MockerFixture, MockType

_TEST_STRING_40_CHAR: Final[str] = "".join(f"{number:02}" for number in range(2, 41, 2))


def test_delay_suppresses_output(
    capsys: pytest.CaptureFixture[str],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(pipx.animate, "STDERR_IS_TTY", True)
    monkeypatch.setenv("COLUMNS", "80")
    delay: Final[float] = 0.9
    delay_started: Final[threading.Event] = threading.Event()

    class _WaitSignalingEvent(threading.Event):
        def wait(self, timeout: float | None = None) -> bool:
            if timeout == delay:
                delay_started.set()
            return super().wait(timeout)

    monkeypatch.setattr(pipx.animate, "Event", _WaitSignalingEvent)

    # the block ends inside the delay, so no frame may appear
    with pipx.animate.animate("asdf", do_animation=True, delay=delay):
        assert delay_started.wait(timeout=5)

    assert "asdf" not in capsys.readouterr().err


@pytest.mark.parametrize(
    ("cursor_control", "escape_sequence"),
    [pytest.param(hide_cursor, "\033[?25l", id="hide"), pytest.param(show_cursor, "\033[?25h", id="show")],
)
def test_cursor_control_uses_ansi(
    capsys: pytest.CaptureFixture[str],
    monkeypatch: pytest.MonkeyPatch,
    cursor_control: Callable[[], None],
    escape_sequence: str,
) -> None:
    monkeypatch.setattr(pipx.animate, "STDERR_IS_TTY", True)
    monkeypatch.setattr(pipx.animate, "WINDOWS", False)

    cursor_control()

    assert capsys.readouterr().err == escape_sequence


def test_animate_clears_after_thread_stops(monkeypatch: pytest.MonkeyPatch, mocker: MockerFixture) -> None:
    animation_clear_started: Final[threading.Event] = threading.Event()
    main_clear_started: Final[threading.Event] = threading.Event()
    writes: Final[list[str]] = []
    clear: Final[str] = f"\r{CLEAR_LINE}"

    def record_write(text: str) -> int:
        if text == clear:
            if threading.current_thread() is threading.main_thread():
                main_clear_started.set()
            else:
                animation_clear_started.set()
                main_clear_started.wait(timeout=1)
        writes.append(text)
        return len(text)

    stderr: Final[MockType] = mocker.create_autospec(sys.stderr, instance=True)
    stderr.write.side_effect = record_write
    mocker.patch.object(pipx.animate.sys, "stderr", stderr)
    monkeypatch.setattr(pipx.animate, "STDERR_IS_TTY", True)
    monkeypatch.setattr(pipx.animate, "EMOJI_SUPPORT", True)
    monkeypatch.setenv("COLUMNS", "80")

    with pipx.animate.animate("message", do_animation=True):
        assert animation_clear_started.wait(timeout=1)

    assert writes[-1] == clear


@pytest.mark.parametrize(
    ("env_columns", "expected_frame_message"),
    [
        pytest.param(45, f"{_TEST_STRING_40_CHAR:.{45 - 6}}...", id="truncated"),
        pytest.param(46, _TEST_STRING_40_CHAR, id="exact"),
        pytest.param(47, _TEST_STRING_40_CHAR, id="spare-column"),
    ],
)
def test_line_lengths_emoji(
    monkeypatch: pytest.MonkeyPatch,
    check_animate_output: Callable[[list[str], int], None],
    env_columns: int,
    expected_frame_message: str,
) -> None:
    monkeypatch.setattr(pipx.animate, "STDERR_IS_TTY", True)
    monkeypatch.setattr(pipx.animate, "EMOJI_SUPPORT", True)
    monkeypatch.setenv("COLUMNS", str(env_columns))

    check_animate_output([f"\r{CLEAR_LINE}{x} {expected_frame_message}" for x in EMOJI_ANIMATION_FRAMES], 4)


@pytest.fixture
def check_animate_output(monkeypatch: pytest.MonkeyPatch) -> Callable[[list[str], int], None]:
    def check(frame_strings: list[str], frames_to_test: int) -> None:
        # draining capsys while the animation thread writes loses a frame written between the read and the truncation
        chars_to_test: Final[int] = len("".join(frame_strings[:frames_to_test]))
        enough_written: Final[threading.Event] = threading.Event()
        stderr: Final[_NotifyingStringIO] = _NotifyingStringIO(chars_to_test, enough_written)
        monkeypatch.setattr(sys, "stderr", stderr)

        with pipx.animate.animate(_TEST_STRING_40_CHAR, do_animation=True):
            assert enough_written.wait(timeout=5)

        assert stderr.getvalue()[:chars_to_test] == "".join(frame_strings)[:chars_to_test]

    return check


class _NotifyingStringIO(io.StringIO):
    def __init__(self, chars: int, reached: threading.Event) -> None:
        super().__init__()
        self._chars = chars
        self._reached = reached

    def write(self, text: str, /) -> int:
        written: Final[int] = super().write(text)
        if len(self.getvalue()) >= self._chars:
            self._reached.set()
        return written


@pytest.mark.parametrize(
    ("env_columns", "expected_frame_message"),
    [
        pytest.param(43, f"{_TEST_STRING_40_CHAR:.{43 - 4}}", id="truncated"),
        pytest.param(44, _TEST_STRING_40_CHAR, id="exact"),
        pytest.param(45, _TEST_STRING_40_CHAR, id="spare-column"),
    ],
)
def test_line_lengths_no_emoji(
    monkeypatch: pytest.MonkeyPatch,
    check_animate_output: Callable[[list[str], int], None],
    env_columns: int,
    expected_frame_message: str,
) -> None:
    monkeypatch.setattr(pipx.animate, "STDERR_IS_TTY", True)
    monkeypatch.setattr(pipx.animate, "EMOJI_SUPPORT", False)
    monkeypatch.setenv("COLUMNS", str(env_columns))

    check_animate_output([f"\r{CLEAR_LINE}{expected_frame_message}{x}" for x in NONEMOJI_ANIMATION_FRAMES], 2)


@pytest.mark.parametrize(
    ("env_columns", "supports_tty"),
    [
        pytest.param(0, True, id="zero-columns"),
        pytest.param(8, True, id="narrow-terminal"),
        pytest.param(16, True, id="threshold"),
        pytest.param(17, False, id="not-tty"),
    ],
)
def test_env_no_animate(
    capsys: pytest.CaptureFixture[str],
    monkeypatch: pytest.MonkeyPatch,
    env_columns: int,
    supports_tty: bool,
) -> None:
    monkeypatch.setattr(pipx.animate, "STDERR_IS_TTY", supports_tty)
    monkeypatch.setenv("COLUMNS", str(env_columns))

    with pipx.animate.animate(_TEST_STRING_40_CHAR, do_animation=True):
        pass

    captured = capsys.readouterr()
    assert (captured.out, captured.err) == ("", f"{_TEST_STRING_40_CHAR}...\n")


def test_animate_skips_spinner_of_task_waiting_its_turn(
    capsys: pytest.CaptureFixture[str],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(pipx.animate, "STDERR_IS_TTY", True)
    monkeypatch.setenv("COLUMNS", "80")
    second_done: Final[threading.Event] = threading.Event()

    def second() -> None:
        with pipx.animate.animate("waiting its turn", do_animation=True):
            # An incorrectly started spinner needs time to emit output.
            time.sleep(0.3)  # simplint: ignore[sleep-in-test]  # spinner timing
        second_done.set()

    fan_out([lambda: second_done.wait(timeout=5), second], sequential=False)

    assert "waiting its turn" not in capsys.readouterr().err


def test_animate_spins_for_task_whose_turn_it_is(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(pipx.animate, "STDERR_IS_TTY", True)
    monkeypatch.setenv("COLUMNS", "80")
    spinning: Final[threading.Event] = threading.Event()
    stderr: Final[_NotifyingStringIO] = _NotifyingStringIO(len("its turn"), spinning)
    monkeypatch.setattr(sys, "stderr", stderr)

    def first() -> None:
        with pipx.animate.animate("its turn", do_animation=True):
            assert spinning.wait(timeout=5)

    fan_out([first, lambda: None], sequential=False)

    assert "its turn" in stderr.getvalue()


@pytest.mark.skipif(sys.platform == "win32", reason="needs a pseudo-terminal")
def test_animate_sizes_the_spinner_to_a_terminal_stderr_when_stdout_is_redirected(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import fcntl  # ruff:ignore[import-outside-top-level]  # only available on POSIX
    import pty  # ruff:ignore[import-outside-top-level]  # only available on POSIX
    import termios  # ruff:ignore[import-outside-top-level]  # only available on POSIX

    controller, terminal = pty.openpty()
    fcntl.ioctl(terminal, termios.TIOCSWINSZ, struct.pack("HHHH", 24, 30, 0, 0))
    expected_frame: Final[str] = f"{EMOJI_ANIMATION_FRAMES[0]} {_TEST_STRING_40_CHAR:.{30 - 6}}..."
    with os.fdopen(terminal, "w", encoding="utf-8") as stderr, os.fdopen(controller, "rb", buffering=0) as screen:
        monkeypatch.setattr(sys, "stderr", stderr)
        monkeypatch.setattr(sys, "__stdout__", io.StringIO())
        monkeypatch.setattr(pipx.animate, "STDERR_IS_TTY", True)
        monkeypatch.setattr(pipx.animate, "EMOJI_SUPPORT", True)
        monkeypatch.delenv("COLUMNS", raising=False)

        decoder: Final[codecs.IncrementalDecoder] = codecs.getincrementaldecoder("utf-8")()
        deadline: Final[float] = time.monotonic() + 5
        drawn = ""
        with pipx.animate.animate(_TEST_STRING_40_CHAR, do_animation=True):
            while (
                expected_frame not in drawn and select.select([screen], [], [], max(deadline - time.monotonic(), 0))[0]
            ):
                drawn += decoder.decode(screen.read(4096))

    assert expected_frame in drawn


@pytest.mark.skipif(sys.platform != "win32", reason="uses the Windows console API")
@pytest.mark.parametrize("cursor_control", [pytest.param(hide_cursor, id="hide"), pytest.param(show_cursor, id="show")])
def test_cursor_control_targets_the_stderr_console(
    monkeypatch: pytest.MonkeyPatch,
    mocker: MockerFixture,
    cursor_control: Callable[[], None],
) -> None:
    assert sys.platform == "win32"  # narrows the platform so the type checker accepts ctypes.windll
    monkeypatch.setattr(pipx.animate, "STDERR_IS_TTY", True)
    get_std_handle: Final[MockType] = mocker.spy(ctypes.windll.kernel32, "GetStdHandle")

    cursor_control()

    get_std_handle.assert_called_once_with(-12)


def test_animate_leaves_a_redirected_stdout_alone(
    capsys: pytest.CaptureFixture[str],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(pipx.animate, "STDERR_IS_TTY", True)
    monkeypatch.setenv("COLUMNS", "80")

    with pipx.animate.animate("message", do_animation=True):
        pass

    captured = capsys.readouterr()
    assert (captured.out, captured.err.endswith(f"\r{CLEAR_LINE}")) == ("", True)
