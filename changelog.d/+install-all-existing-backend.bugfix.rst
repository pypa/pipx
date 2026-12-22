``pipx install-all --backend`` keeps the recorded pip args of an environment that already exists, since that
environment keeps its recorded backend, so ``--force`` no longer fails on an option the other backend does not know.
