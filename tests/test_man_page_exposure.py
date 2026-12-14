from __future__ import annotations

import os
from typing import TYPE_CHECKING

from pipx.commands import common

if TYPE_CHECKING:
    from pathlib import Path


def test_summary_source_matches_rejects_hardlinked_file_at_another_path(tmp_path: Path) -> None:
    # pip hardlinks files out of its wheel cache, so two environments can hold the same inode at different paths.
    # A link into one of them does not expose the other one copy.
    (first := tmp_path / "venvs" / "first" / "man6" / "tool.6").parent.mkdir(parents=True)
    first.write_text("page", encoding="utf-8")
    (second := tmp_path / "venvs" / "second" / "man6" / "tool.6").parent.mkdir(parents=True)
    os.link(first, second)
    (destination := tmp_path / "man" / "man6" / "tool.6").parent.mkdir(parents=True)
    destination.symlink_to(second)

    summary_source_matches = common._summary_source_matches  # ruff:ignore[private-member-access]  # the ownership test
    assert (summary_source_matches(destination, first), summary_source_matches(destination, second)) == (False, True)
