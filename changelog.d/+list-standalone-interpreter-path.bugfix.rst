``pipx list`` marks interpreters inside the standalone Python cache as ``(standalone)`` even when ``PIPX_HOME`` is a
symlink. Interpreters in sibling directories such as ``pyenv`` lose the incorrect label.
