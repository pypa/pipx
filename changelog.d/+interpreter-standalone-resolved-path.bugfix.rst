``pipx interpreter prune`` no longer removes a standalone Python build still in use when ``PIPX_HOME`` is a symlink or
the recorded interpreter path holds ``..``; ``pipx interpreter list`` and ``upgrade`` now see those environments too.
