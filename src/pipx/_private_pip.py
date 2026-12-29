from __future__ import annotations

__lazy_modules__ = ["json", "runpy", "subprocess"]

import json
import os
import runpy
import subprocess
import sys
from typing import TYPE_CHECKING, Final

from .redact import has_rejected_url_credentials

if TYPE_CHECKING:
    from collections.abc import Callable, Sequence


def _run() -> None:
    sys.addaudithook(lambda event, details: _protect_child(details[1]) if event == "subprocess.Popen" else None)
    sys.argv[1:] = json.loads(os.environ.pop("PIPX_PRIVATE_PIP_ARGS"))
    if "install" in sys.argv[1:]:
        # Modern pip can keep build dependency resolution in this process. Bundled pip may predate the feature.
        feature: Final[str] = "--use-feature=inprocess-build-deps"
        probe: Final[str] = (
            "import sys; sys.path[:1] = list(filter(None, sys.path[:1])); "
            "import runpy; runpy.run_module('pip', run_name='__main__', alter_sys=True)"
        )
        if not subprocess.run(
            [sys.executable, "-c", probe, feature, "--version"], capture_output=True, check=False
        ).returncode:
            sys.argv.insert(1, feature)
    runpy.run_module("pip", run_name="__main__", alter_sys=True)


def _protect_child(
    command: str | Sequence[str | bytes | os.PathLike[str]],
    is_private: Callable[[str], bool] = has_rejected_url_credentials,
) -> None:
    # Pip can start another installer with the original flags when building a dependency or switching interpreters.
    args = (command,) if isinstance(command, str) else command
    if any(is_private(os.fsdecode(arg)) for arg in args):
        msg = "Use a credential helper when pip forwards authenticated URLs to another process."
        raise PermissionError(msg)


if __name__ == "__main__":
    _run()


__all__: list[str] = []
