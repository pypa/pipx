``pipx install-all`` now translates snapshot options for the backend an existing environment uses.
Previously, ``--force --backend uv`` could pass uv's ``--default-index`` to pip and fail.
