Reject an empty or blank package spec, such as ``pipx install "$PKG"`` with ``PKG`` unset, instead of installing the
project in the working directory. ``pipx run``, ``pipx inject`` and ``--preinstall`` reject it too.
