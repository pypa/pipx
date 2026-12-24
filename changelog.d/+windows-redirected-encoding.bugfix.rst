Stop ``pipx`` crashing with ``UnicodeEncodeError`` when its output is redirected on Windows and a path is outside the ANSI code page; the undecodable character is now replaced in the output instead.
