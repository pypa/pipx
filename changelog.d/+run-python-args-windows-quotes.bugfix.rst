On Windows, ``pipx run --python-args`` and a quoted ``pipx runpip`` command line now drop the quotes around each
argument, as ``--pip-args`` already does: ``-W "ignore:some message"`` reaches Python and ``list --format 'freeze'``
reaches pip without the quotes. Backslashes stay path separators, ``\"`` is a literal quote, and an apostrophe inside a
word, as in ``C:\Users\O'Brien``, stays literal in all three, including ``--pip-args``. An unclosed quote in a
``pipx runpip`` command line now reports ``invalid pip arguments`` instead of a traceback.
