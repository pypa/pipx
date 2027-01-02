``pipx install --force --lock``, ``pipx install-all --force`` and ``pipx manifest sync`` no longer remove the injected
packages of an environment they rebuild from a lock file; they fail and leave the environment unchanged.
