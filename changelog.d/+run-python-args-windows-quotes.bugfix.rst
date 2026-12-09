On Windows, ``pipx run --python-args`` and a quoted ``pipx runpip`` command line now drop the quotes around each
argument, as ``--pip-args`` already does: ``-W "ignore:some message"`` reaches Python and ``list --format 'freeze'``
reaches pip without the quotes, and backslashes stay path separators. An unclosed quote in a ``pipx runpip`` command
line now reports ``invalid pip arguments`` instead of a traceback.
