``pipx upgrade-all`` and ``pipx reinstall-all`` now skip a legacy environment directory when ``--skip`` names that
directory, or its normalized package name when no other environment shares it.
