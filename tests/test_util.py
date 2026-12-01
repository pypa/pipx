from __future__ import annotations

import os
from pathlib import Path
from typing import Final

from pipx.redact import redact_url_credentials
from pipx.util import cli_operand_path, full_package_description


def test_full_package_description_of_bare_spec_hides_url_credentials() -> None:
    spec: Final[str] = "helper @ http://u:s3cr3ttok@host/helper-1.0-py3-none-any.whl"

    assert full_package_description(spec, spec) == redact_url_credentials(spec)


def test_cli_operand_path_prefixes_a_leading_dash() -> None:
    assert cli_operand_path(Path("-q")) == f".{os.sep}-q"
    assert cli_operand_path(Path("./-q")) == f".{os.sep}-q"


def test_cli_operand_path_keeps_ordinary_paths() -> None:
    assert cli_operand_path(Path("script.py")) == "script.py"
    assert cli_operand_path(Path("subdir") / "-q") == str(Path("subdir") / "-q")
