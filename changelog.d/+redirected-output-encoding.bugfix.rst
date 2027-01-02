Stop ``pipx list``, ``pipx environment``, ``pipx --help`` and other commands from crashing with ``UnicodeEncodeError`` on
Windows when their output is redirected and a pipx path has characters outside the ANSI code page. pipx writes the
output as UTF-8 in that case.
