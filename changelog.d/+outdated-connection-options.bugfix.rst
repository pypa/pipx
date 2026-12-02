``pipx list --outdated`` and the update check of ``pipx upgrade-all`` now pass the recorded ``--proxy``, ``--cert``,
``--client-cert``, ``--timeout`` and ``--retries`` pip options along with the index options, so the check reaches the
index the same way ``pipx upgrade`` does instead of connecting to it directly.
