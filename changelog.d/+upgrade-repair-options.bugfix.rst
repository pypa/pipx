Make ``pipx upgrade`` and ``pipx upgrade-all`` apply their ``--cooldown``, ``PIPX_COOLDOWN``, ``--index-url`` and
``--pip-args`` when they first rebuild an environment left half changed by an interrupted pipx run.
