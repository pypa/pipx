``pipx install --force`` and ``pipx reinstall`` report a file that blocks the trash directory instead of raising
``FileExistsError``, and leave both the file and the environment in place.
