``pipx expose`` and ``pipx unexpose`` leave the links unchanged when they cannot write ``pipx_metadata.json``, and
``pipx expose`` on an already exposed environment no longer rewrites it.
