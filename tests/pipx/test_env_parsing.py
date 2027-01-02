from __future__ import annotations

import pytest

from pipx._env_parsing import compute_cooldown, compute_fetch_python, compute_max_logs, compute_trusted_uids  # ruff:ignore[import-private-name]  # mirrors the private source path
from pipx.constants import FetchPythonOptions


@pytest.mark.parametrize(
    ("missing_raw", "python_raw", "expected_option", "expected_invalid"),
    [
        pytest.param(None, None, FetchPythonOptions.NEVER, False, id="unset"),
        pytest.param("1", None, FetchPythonOptions.MISSING, False, id="legacy-truthy"),
        pytest.param("0", None, FetchPythonOptions.NEVER, False, id="legacy-falsy"),
        pytest.param(" False ", None, FetchPythonOptions.NEVER, False, id="legacy-whitespace-falsy"),
        pytest.param("n", None, FetchPythonOptions.NEVER, False, id="legacy-falsy-n"),
        pytest.param(None, "always", FetchPythonOptions.ALWAYS, False, id="explicit-always"),
        pytest.param(None, " always ", FetchPythonOptions.ALWAYS, False, id="whitespace-padded"),
        pytest.param(None, "   ", FetchPythonOptions.NEVER, False, id="whitespace-only"),
        pytest.param(None, "", FetchPythonOptions.NEVER, False, id="empty"),
        pytest.param(None, " Always ", FetchPythonOptions.NEVER, True, id="padded-wrong-case"),
        pytest.param(None, "garbage", FetchPythonOptions.NEVER, True, id="invalid-value"),
    ],
)
def test_compute_fetch_python(
    missing_raw: str | None,
    python_raw: str | None,
    expected_option: FetchPythonOptions,
    expected_invalid: bool,
) -> None:
    option, invalid = compute_fetch_python(missing_raw, python_raw)
    assert option is expected_option
    assert invalid is expected_invalid


@pytest.mark.parametrize(
    ("raw", "expected_days", "expected_invalid"),
    [
        pytest.param(None, None, False, id="unset"),
        pytest.param("  ", None, False, id="blank"),
        pytest.param("7", 7, False, id="days"),
        pytest.param(" 7 ", 7, False, id="whitespace-padded"),
        pytest.param("0", 0, False, id="zero"),
        pytest.param("-1", None, True, id="negative"),
        pytest.param("garbage", None, True, id="not-an-integer"),
    ],
)
def test_compute_cooldown(raw: str | None, expected_days: int | None, expected_invalid: bool) -> None:
    assert compute_cooldown(raw) == (expected_days, expected_invalid)


@pytest.mark.parametrize(
    ("raw", "expected_logs", "expected_invalid"),
    [
        pytest.param(None, 10, False, id="unset"),
        pytest.param("", 10, False, id="empty"),
        pytest.param("   ", 10, False, id="whitespace-only"),
        pytest.param("10", 10, False, id="default"),
        pytest.param(" 5 ", 5, False, id="whitespace-padded"),
        pytest.param("0", 0, False, id="zero"),
        pytest.param("-1", 10, True, id="negative"),
        pytest.param("garbage", 10, True, id="not-an-integer"),
    ],
)
def test_compute_max_logs(raw: str | None, expected_logs: int, expected_invalid: bool) -> None:
    assert compute_max_logs(raw) == (expected_logs, expected_invalid)


@pytest.mark.parametrize(
    ("raw", "expected", "invalid"),
    [
        pytest.param(None, frozenset(), False, id="unset"),
        pytest.param("", frozenset(), False, id="empty"),
        pytest.param("   ", frozenset(), False, id="whitespace"),
        pytest.param("501", frozenset({501}), False, id="single"),
        pytest.param(" 501 , 502 ", frozenset({501, 502}), False, id="two-with-spaces"),
        pytest.param("0", frozenset({0}), False, id="root"),
        pytest.param("501,501", frozenset({501}), False, id="duplicate"),
        pytest.param("abc", frozenset(), True, id="word"),
        pytest.param("501,abc", frozenset(), True, id="one-word"),
        pytest.param("-1", frozenset(), True, id="negative"),
        pytest.param("+501", frozenset(), True, id="plus"),
        pytest.param("501,", frozenset(), True, id="trailing-comma"),
        pytest.param("4294967296", frozenset(), True, id="too-large"),
        pytest.param("9" * 5000, frozenset(), True, id="long-number"),
        # Arabic-Indic digits are decimal to str.isdecimal(), but not ASCII
        pytest.param("٥٠١", frozenset(), True, id="non-ascii-digits"),  # ruff:ignore[ambiguous-unicode-character-string]
    ],
)
def test_compute_trusted_uids(raw: str | None, expected: frozenset[int], *, invalid: bool) -> None:
    assert compute_trusted_uids(raw) == (expected, invalid)
