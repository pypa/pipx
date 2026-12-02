from __future__ import annotations

import os
from pathlib import Path
from typing import Final

import pytest

from pipx.redact import redact_url_credentials
from pipx.util import cli_operand_path, full_package_description


def test_full_package_description_of_bare_spec_hides_url_credentials() -> None:
    spec: Final[str] = "helper @ http://u:s3cr3ttok@host/helper-1.0-py3-none-any.whl"

    assert full_package_description(spec, spec) == redact_url_credentials(spec)


@pytest.mark.parametrize(
    ("path", "expected"),
    [
        pytest.param("-q", f".{os.sep}-q", id="leading-dash"),
        pytest.param("-", f".{os.sep}-", id="single-dash"),
        pytest.param("./-q", f".{os.sep}-q", id="dot-slash"),
        pytest.param("script.py", "script.py", id="ordinary"),
        pytest.param("subdir/-q", f"subdir{os.sep}-q", id="nested"),
    ],
)
def test_cli_operand_path(path: str, expected: str) -> None:
    assert cli_operand_path(Path(path)) == expected
