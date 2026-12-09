When ``pipx ensurepath --global`` cannot read or write the system PATH configuration file, the error now names the
file and the reason, and suggests running pipx with ``sudo`` or adding the bin directory to ``PATH`` yourself.
