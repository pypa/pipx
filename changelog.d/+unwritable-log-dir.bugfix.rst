When pipx cannot write any log directory, ``pipx list`` and ``pipx environment`` now run without a log instead of
crashing with a traceback, and other commands report the directory and how to pick a writable one.
