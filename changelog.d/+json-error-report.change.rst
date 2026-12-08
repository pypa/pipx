With ``--output json``, ``pipx upgrade``, ``pipx upgrade-all``, ``pipx reinstall-all``, ``pipx repair`` and ``pipx
manifest sync`` no longer wrap an error message to the terminal width. When a pip, uv or other command pipx runs fails,
the message of ``pipx install``, ``pipx inject``, ``pipx reinstall``, ``pipx interpreter upgrade`` and these commands
ends with that command's output, on its own lines, and that output goes to stderr instead of stdout beside the JSON
document. The JSON message for a package name that looks like a path keeps the path whole. On the terminal, the error
messages of ``pipx upgrade --install``, ``pipx reinstall`` and ``pipx manifest sync`` now read like those of ``pipx
install``.
