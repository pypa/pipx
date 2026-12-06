``pipx uninstall``, ``pipx reinstall``, ``pipx inject``, and ``pipx uninject`` report an environment that does not
exist instead of raising ``NotADirectoryError`` when the path in ``$PIPX_HOME/venvs`` is not a directory. They exit
with status 1 and leave the entry in place.
