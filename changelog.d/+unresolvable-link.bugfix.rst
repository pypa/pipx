A link in ``PIPX_BIN_DIR``, a man section or the completion directory whose target ``pipx`` cannot reach, because it
lies below a file or a directory the user cannot search, no longer makes ``pipx list``, ``install``, ``uninstall`` and
the other commands that scan those directories fail with an ``OSError``; ``pipx`` treats the link as not its own.
