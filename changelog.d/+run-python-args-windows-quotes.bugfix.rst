On Windows, ``pipx run --python-args`` now drops the quotes around each argument, as ``--pip-args`` already does, so
an option such as ``-W "ignore:some message"`` reaches Python without the quotes, and backslashes stay path separators.
