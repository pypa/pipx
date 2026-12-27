``pipx install --force --lock`` and ``pipx manifest sync`` with a lock now fail for an environment with injected
packages, leaving it unchanged, instead of silently removing them.
