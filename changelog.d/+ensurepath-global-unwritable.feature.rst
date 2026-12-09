When ``pipx ensurepath --global`` cannot read or write the system PATH configuration file, the error now names the
file and the reason, and tells you to add the bin directory to ``PATH`` yourself, or to run pipx with ``sudo`` when
access was refused.
