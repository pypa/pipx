The pip backend now runs ``pip install`` and ``pip list --outdated`` from the pipx home instead of the environment's
root. pip looked up an index or requirement location as a relative path there first, so a data file a dependency had
put in the environment could stand in for the index on a later ``upgrade``, ``inject`` or ``install --force``.
