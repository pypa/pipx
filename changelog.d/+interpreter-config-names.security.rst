pipx no longer exposes an app named ``pyvenv.cfg``, ``pybuilddir.txt``, ``lib`` or ``*._pth``. In the bin directory,
such a file changed the ``sys.path`` or standard library of a Python installed or linked there, or stopped it from
starting.
