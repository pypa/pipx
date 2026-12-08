``pipx expose`` and ``pipx unexpose`` leave exposed links unchanged when they cannot write ``pipx_metadata.json``, and
``pipx expose`` no longer rewrites that file for an environment that is already exposed.
