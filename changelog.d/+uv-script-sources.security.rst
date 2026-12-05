Preserve local package sources in uv tool runs. Scripts run with interpreter arguments now use their inline uv settings
and lockfiles. On POSIX, uv reads script locks only from locations protected against changes by other accounts.
