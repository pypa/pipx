``pipx install-all`` now translates snapshot options for the backend an existing environment keeps, so
``--force --backend uv`` no longer passes uv's ``--default-index`` to pip. Without ``--force``, it skips an existing
environment even when the recorded options have no equivalent for the requested backend or the wheel it came from has
moved.
