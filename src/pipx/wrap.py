from __future__ import annotations

__lazy_modules__ = ["textwrap"]

import os
import textwrap
from typing import TYPE_CHECKING, Final

if TYPE_CHECKING:
    from typing import TextIO


def pipx_wrap(text: str, subsequent_indent: str = "", *, keep_newlines: bool = False, stream: TextIO) -> str:
    """Wrap text to the width of the terminal the stream writes to, keeping paragraphs apart.

    :param text: the text to wrap, dedented and stripped first.
    :param subsequent_indent: the indent of the lines after the first one.
    :param keep_newlines: keep the line breaks of the text instead of joining its paragraphs.
    :param stream: the stream the text is written to, whose terminal sets the width.
    :returns: the wrapped text.
    """
    width: Final[int] = max(terminal_size(stream, fallback=(80, 40)).columns, 40) - 2
    dedented: Final[str] = textwrap.dedent(text).strip()
    return "\n".join(
        textwrap.fill(line, width=width, subsequent_indent=subsequent_indent, break_on_hyphens=False)
        for line in (dedented.splitlines() if keep_newlines else [dedented])
    )


def terminal_size(stream: TextIO, *, fallback: tuple[int, int]) -> os.terminal_size:
    """Measure the terminal a stream writes to, letting ``COLUMNS`` and ``LINES`` override it like the standard library.

    :param stream: the stream whose terminal to measure; ``shutil.get_terminal_size`` always measures standard output.
    :param fallback: the columns and lines to use when the stream is not a terminal.
    :returns: the size of the terminal.
    """
    columns, lines = (_positive_environment_number(name) for name in ("COLUMNS", "LINES"))
    if not (columns and lines):
        try:
            measured = os.get_terminal_size(stream.fileno())
        except (AttributeError, ValueError, OSError):  # no stream, one without a file descriptor, or not a terminal
            measured = os.terminal_size(fallback)
        columns, lines = columns or measured.columns or fallback[0], lines or measured.lines or fallback[1]
    return os.terminal_size((columns, lines))


def _positive_environment_number(name: str) -> int:
    try:
        return max(int(os.environ.get(name, "0")), 0)
    except ValueError:
        return 0


def unwrapped(text: str) -> str:
    """Join text written over several source lines into one line, for a message wrapped once its stream is known.

    :param text: the text, such as an indented triple-quoted string.
    :returns: the stripped lines of the text joined by single spaces.
    """
    return " ".join(line for raw_line in text.splitlines() if (line := raw_line.strip()))


def escape_control_chars(text: str) -> str:
    """Replace non-printable characters with Python escape sequences so terminal output stays literal.

    :param text: the text to prepare for terminal output.
    :returns: the text with non-printable characters replaced by escape sequences.
    """
    if text.isprintable():
        return text
    return "".join(ch if ch.isprintable() else repr(ch)[1:-1] for ch in text)


__all__ = [
    "escape_control_chars",
    "pipx_wrap",
    "terminal_size",
    "unwrapped",
]
