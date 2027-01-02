``pipx manifest sync`` now reads a ``pipx.toml`` saved as UTF-8 with a byte order mark. ``pipx manifest lock`` still
refuses such a file, since ``nab`` cannot read it, and now says why.
