``pipx install`` and ``pipx runpip`` report a store entry that is not a directory instead of raising
``NotADirectoryError`` when the path in ``$PIPX_HOME/venvs`` is a file. They exit with status 1 and leave the entry in
place.
