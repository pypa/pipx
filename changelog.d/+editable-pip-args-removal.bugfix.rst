Remove ``--editable`` / ``-e`` together with its parsed option value whenever pipx strips editable options from
``pip_args`` (for non-path installs, shared-library maintenance, locked installs, and ``runpip`` metadata sync), so a
one-shot option such as ``--target`` placed after ``--editable`` in a snapshot cannot be left behind and replayed.
