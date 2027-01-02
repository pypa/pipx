############
 Run scripts
############

Run an app or a script in a temporary environment with ``pipx run``, without installing it first. pipx downloads the
package, caches the environment, and runs the app. Under the `uv <https://github.com/astral-sh/uv>`__ backend, pipx
hands packages to ``uv tool run``. It hands local scripts with inline metadata to ``uv run --script`` when neither
``--with`` nor ``--python-args`` is given. When a local script has uv settings or a lockfile, ``--python-args`` uses
``uv sync --script``. uv caches packages, while a script's environment stays in pipx's cache.

Save local scripts as UTF-8. pipx accepts a leading UTF-8 byte order mark. If opening or decoding a script file or
named pipe fails, pipx reports its path.

uv ignores inline metadata that directly follows a byte order mark. Under the uv backend, pipx then installs the
script's dependencies into an environment it manages itself. Save a script with uv settings or a uv lockfile without
the mark so uv can apply them.

***********************
 Run a specific version
***********************

The ``PACKAGE`` argument is a `requirement specifier
<https://packaging.python.org/en/latest/glossary/#term-Requirement-Specifier>`_, so you can pin versions, ranges, or
extras:

.. code-block:: console

    $ pipx run mpremote==1.20.0
    $ pipx run --spec esptool==4.6.2 esptool.py
    $ pipx run --spec 'esptool>=4.5' esptool.py

Quote any specifier that contains ``>``, ``<``, or spaces.

When pipx hands a tool to uv, use an absolute URL for a direct reference, such as
``name @ https://example.org/package.whl``. Use ``name==1.2`` to ask for a release by version.

***********************
 Add extra dependencies
***********************

``--with PKG`` adds packages to the temporary environment alongside the app. Repeat it to add more. For a script,
``--with`` requires a ``# /// script`` metadata block; pipx adds the packages to its declared dependencies:

.. code-block:: console

    $ pipx run --with requests --with rich my-script.py

pipx resolves the ``--with`` packages together with the app, so ``--with`` can also pin or cap one of the app's own
dependencies:

.. code-block:: console

    $ pipx run --with 'click<8.2' black --version

With the uv backend, ``--with`` installs the script's dependencies and the extra packages together in one environment.
For a local script that declares uv settings or has a uv lockfile, add the extra dependencies to the script instead
and run it without ``--with`` so uv can apply those settings and the lock. Save a downloaded or piped script to a file
before running it with inline uv settings.

*************************
 Pass arguments to Python
*************************

``--python-args ARGS`` forwards arguments to the interpreter that runs the app, rather than to the app itself:

.. code-block:: console

    $ pipx run --python-args "-X dev" my-script.py

************************
 Run from source control
************************

``pipx run`` accepts source-control URLs, with the same syntax as ``pipx install`` (see
:ref:`install-from-source-control`). Using ``black`` as an example:

.. code-block:: console

    $ pipx run git+https://github.com/psf/black.git
    $ pipx run git+https://github.com/psf/black.git@branch

Use ``--spec`` when the executable name differs from the package name or when installing from an archive URL:

.. code-block:: console

    $ pipx run --spec https://github.com/psf/black/archive/18.9b0.zip black

Use an absolute file URL in a named direct reference when running through ``uv tool run``.

The app name after ``--spec`` selects the app from the package even if a file with that name exists in the working
directory.

***************
 Run from a URL
***************

pipx downloads a script with Python's ``urllib``, which cannot send credentials embedded in an HTTP URL. ``pipx run``
and ``pipx install`` therefore refuse an ``http`` or ``https`` script URL with a ``user@`` or ``user:password@`` part.
The same check applies to redirect targets. An HTTPS download can redirect only to HTTPS. An HTTP download can
redirect to HTTP or HTTPS.

The server must send a ``Content-Length`` or use chunked transfer encoding so pipx can verify that the download is
complete. For a server that sends neither, download and verify the script separately, then run the local file.

.. code-block:: console

    $ pipx run https://gist.githubusercontent.com/cs01/fa721a17a326e551ede048c5088f9e0f/raw/6bdfbb6e9c1132b1c38fdd2f195d4a24c540c324/pipx-demo.py

A script read from a URL or a named pipe has no directory of its own, so pipx starts it with ``python -P``: it cannot
import modules from the directory you run ``pipx run`` in. The same holds for apps declared as ``pipx.run`` entry points
and for apps run with ``--python-args``.

.. _run-pep-723:

*****************************************
 Run a script with dependencies (PEP 723)
*****************************************

Use an explicit path such as ``./report=final.py`` or pass ``--path`` when a local script name resembles a requirement.
Running a project directory selects an entry point from that project. The ``--pypackages`` option requires an app name.

A script can declare its own dependencies with `inline script metadata
<https://packaging.python.org/en/latest/specifications/inline-script-metadata/>`_. pipx reads the ``# /// script`` block
and installs the listed packages before running:

.. code-block:: python

    # test.py

    # /// script
    # dependencies = ["requests"]
    # ///

    import sys
    import requests

    project = sys.argv[1]
    data = requests.get(f"https://pypi.org/pypi/{project}/json").json()
    print(data["info"]["version"])

.. code-block:: console

    $ pipx run test.py pipx
    1.9.0

pipx caches an environment keyed to the script's dependency list. Changing the dependencies builds a fresh one. Under
the uv backend, when pipx can hand off to ``uv run --script``, it keys the environment to the script's path and uv
syncs the dependencies into it on each run. Under both backends a changed ``--python``, ``--pip-args`` or
``--cooldown`` also builds a fresh one. Use ``--refresh`` to rebuild it. When pipx manages the script environment, it
reuses the environment only after installation completes. A retry after an interrupted install builds a fresh one.

uv looks for a lockfile beside the resolved script. On POSIX, keep that location in a directory where another account
cannot add or replace the lockfile.

On Windows under the uv backend, a ``--refresh`` or ``--no-cache`` run of a script that another run is still executing
leaves that run's environment alone: it builds a throwaway one for itself, and after ``--refresh`` the next run to find
the cached environment idle rebuilds it.

When the block sets ``requires-python``, pipx keeps the default Python if it satisfies the constraint and otherwise
looks for an interpreter that does, the same way ``pipx install`` does (see :doc:`standalone-python`). An explicit
``--python`` that fails the constraint is an error. Both backends follow this rule.

On POSIX, use a per-user install for local scripts with restricted permissions, including scripts in a private
directory. For example, ``pipx install ./test.py`` keeps the environment and installer staging files accessible only to
your account. A global install requires a publicly readable source in a publicly traversable directory.

**********
 Verify it
**********

.. code-block:: console

    $ pipx run pycowsay moo

A successful run prints the app's own output; nothing is left installed afterward.
