Update the record of an injected package when ``pipx runpip ENV install`` reinstalls it, so ``pipx list``, ``reinstall``
and ``upgrade --include-injected`` see its new version, source and index options.
