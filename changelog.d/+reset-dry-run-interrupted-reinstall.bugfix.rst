``pipx reset --dry-run`` includes environments whose virtual environment directory is missing or partially recreated
after an interrupted reinstall, along with their exposed apps, manual pages, and completions. ``pipx reset`` and
``pipx uninstall-all`` now unlink those resources even when another environment is uninstalled first, and a failed
restore of such an environment stops them before anything is uninstalled.
