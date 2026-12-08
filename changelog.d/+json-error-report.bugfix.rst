With ``--output json``, ``pipx upgrade``, ``pipx upgrade-all``, ``pipx reinstall-all``, ``pipx repair`` and ``pipx
manifest sync`` no longer wrap an error message to the terminal width. When a pip, uv or other command pipx runs fails,
the message of ``pipx install``, ``pipx inject``, ``pipx reinstall``, ``pipx interpreter upgrade`` and these commands
ends with that command's output, on its own lines. The JSON message for a package name that looks like a path keeps the
path whole, and the output of such a command no longer lands on stdout beside the JSON document. On the terminal,
``pipx upgrade --install``, ``pipx reinstall`` and ``pipx manifest sync`` no longer repeat pip's errors, and their
messages now read like those of ``pipx install``.
