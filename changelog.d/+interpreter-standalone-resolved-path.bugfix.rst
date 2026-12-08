``pipx interpreter list``, ``prune`` and ``upgrade`` now find the environments that use a standalone Python build when
``PIPX_HOME`` is reached through a symlink or the recorded interpreter path holds ``..``, so ``prune`` no longer
removes a build still in use.
