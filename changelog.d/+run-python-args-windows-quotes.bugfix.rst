On Windows, ``pipx run --python-args`` and a quoted ``pipx runpip`` command line now drop the quotes around each
argument, as ``--pip-args`` already does: ``-W "ignore:some message"`` reaches Python and ``list --format 'freeze'``
reaches pip without the quotes. In all three, and in ``--pip-args``, a single quote quotes only at the start of a word
or right after ``=``, ``\"`` is a literal quote unless it ends the word, and other backslashes stay path separators, so
``C:\Users\O'Brien``, ``--find-links='C:\My Dir'`` and ``"C:\My Dir\"`` all work. An unclosed quote in a
``pipx runpip`` command line now reports ``invalid pip arguments`` instead of a traceback.
