``pipx reset --dry-run`` now lists the apps and manual pages of an environment left by an interrupted reinstall; ``pipx
reset`` and ``pipx uninstall-all`` remove them, and stop before uninstalling anything if restoring that environment
fails.
