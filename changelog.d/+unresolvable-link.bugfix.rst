``pipx`` skips unresolvable symlinks when scanning its app, manual page or shell completion directories. An unrelated
link with an inaccessible target no longer interrupts commands such as ``pipx list`` and ``pipx uninstall``.
