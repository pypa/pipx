When a package spec names a local path that does not exist, such as ``pipx install ./my-projct`` with a typo, the error
now says that the path does not exist instead of ``Unable to parse package spec``. ``pipx inject``, ``pipx run --spec``
and ``pipx install-all`` report it the same way.
