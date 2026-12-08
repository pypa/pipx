With ``--output json``, error messages from ``pipx install``, ``pipx inject``, ``pipx interpreter upgrade`` and uncaught
errors are no longer wrapped or indented, and a failed ``pipx inject`` ends its message with the installer's output. On
the terminal, ``pipx reinstall``, ``pipx upgrade-all`` and ``pipx interpreter upgrade`` print that output on its own
lines.
