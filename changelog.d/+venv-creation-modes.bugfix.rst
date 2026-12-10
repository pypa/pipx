On POSIX, a fresh install or managed run with an existing interpreter can use ``umask 0002`` when the existing
parent directories pass pipx's permission checks. pipx masks group and other write permissions when it creates
its home and virtual environment directories or installs shared pip.
