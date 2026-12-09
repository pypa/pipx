When a ``--global`` command cannot create its folders and ``PIPX_GLOBAL_*`` variables are set, the suggested ``sudo``
command now keeps those variables, so pipx uses the same folders when run as root. When the system forbids the change
even for root, the error no longer suggests ``sudo``.
