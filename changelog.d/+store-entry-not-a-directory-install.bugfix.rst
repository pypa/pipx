``pipx install`` and ``pipx runpip`` now exit with an error instead of a traceback when ``$PIPX_HOME/venvs/<package>``
is a file or a broken symlink, and leave it in place.
