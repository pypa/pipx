When a ``--global`` command cannot create a folder that ``PIPX_GLOBAL_HOME`` or another ``PIPX_GLOBAL_*`` variable
points at, the suggested ``sudo`` command now keeps those variables, so pipx uses the same folders when run as root.
