``pipx install -e`` and ``pipx uninstall`` no longer end in a traceback when an editable project's ``pyproject.toml`` or
``setup.cfg`` is not valid UTF-8: pipx treats it as declaring no data files, as it already does for ``setup.py``.
