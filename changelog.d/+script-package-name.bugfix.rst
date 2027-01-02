Fix ``pipx inject`` of a single :pep:`723` script and ``pipx run --spec`` with a script, which handed the ``.py`` file
to the installer and failed with ``Invalid requirement`` under pip or ``Failed to parse`` under uv.
