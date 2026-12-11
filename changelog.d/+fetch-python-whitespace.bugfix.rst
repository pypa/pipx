When ``PIPX_FETCH_PYTHON`` holds surrounding whitespace, pipx reads the value instead of refusing it for every
command, and a blank value counts as unset, as it does for ``PIPX_COOLDOWN`` and ``PIPX_MAX_LOGS``.
