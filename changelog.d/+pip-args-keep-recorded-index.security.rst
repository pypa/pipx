``--pip-args`` that name no index, such as ``--pip-args=--no-cache-dir``, no longer drop the recorded index options on
``pipx upgrade``, ``pipx upgrade-all``, ``pipx install --upgrade``, ``pipx install-all`` and a ``pipx inject`` of the
main package. The package name went to the default index, where anyone can register it, and the record lost the index,
so later upgrades stayed there. An explicit default index or ``--no-index`` now replaces the recorded index.
