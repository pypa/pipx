With ``--output json``, ``pipx upgrade``, ``pipx upgrade-all``, ``pipx reinstall-all``, ``pipx repair`` and ``pipx
manifest sync`` report unwrapped error messages that end with the failed installer's output, which now goes to stderr so
stdout holds only the JSON document. On the terminal, the errors of ``pipx upgrade --install``, ``pipx reinstall`` and
``pipx manifest sync`` read like those of ``pipx install``.
