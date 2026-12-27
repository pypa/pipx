##############
 Tool manifest
##############

Declare a set of pipx tools in one file and install, upgrade, or prune them as a unit with ``pipx manifest``.

*******************
 Write the manifest
*******************

The manifest is a ``pipx.toml`` file. Each dependency group holds one `PEP 508 <https://peps.python.org/pep-0508/>`__
package requirement and names its pipx environment. ``project.dependencies`` must be an empty list so each group
resolves on its own; pipx rejects the manifest otherwise:

.. code-block:: toml

    [project]
    name = "pipx-tools"
    version = "1"
    dependencies = []
    requires-python = ">=3.10"

    [dependency-groups]
    black = ["black>=25,<26"]
    httpie = ["httpie"]

    [tool.pipx]
    version = "1.0"

    [tool.pipx.tools.black]
    apps = ["black"]
    lock = "pylock.black.toml"

    [tool.pipx.tools.httpie]
    apps = ["http", "https"]

Add a ``tool.pipx.tools`` table only when a tool needs policy beyond its package requirement. A tool table may set
``suffix``, ``apps``, ``include-dependencies``, ``include-resources-from``, ``expose``, or ``lock``. Use
``include-resources-from = ["PACKAGE"]`` to select dependency resources; do not combine it with
``include-dependencies``. Relative ``lock`` paths start from the manifest directory. Put `nab
<https://pypi.org/project/nab/>`__ settings in ``tool.nab``.

Use the normalized package name plus its suffix as the environment name when a tool sets a suffix:

.. code-block:: toml

    [dependency-groups]
    black-24 = ["black==24.10.0"]

    [tool.pipx.tools.black-24]
    suffix = "-24"
    apps = ["black"]

Package requirements use PEP 508 syntax without environment markers.

******************
 Lock the manifest
******************

``nab`` resolves each locked dependency group into a `PEP 751 <https://peps.python.org/pep-0751/>`__ lock file.
Install it, then generate the declared locks:

.. code-block:: console

    $ pipx install nab
    $ pipx manifest lock ./pipx.toml

``pipx manifest lock`` passes the manifest to ``nab`` once per locked dependency group, and records that group as the
lock's default so installers select it. Existing locks seed their replacements, and pipx overwrites the declared files
only after every resolution succeeds. Entries without ``lock`` stay unlocked. ``pipx manifest lock`` refuses to run
when a ``lock`` path resolves outside the manifest directory. On POSIX, keep the manifest and lock files in locations
that other accounts cannot modify. A private project directory under ``/tmp`` works. If you edit a lock during
resolution, pipx leaves your edit in place. ``pipx manifest sync`` can read locks kept elsewhere.

*******************
 Apply the manifest
*******************

.. code-block:: console

    $ pipx manifest sync ./pipx.toml

``sync`` installs, upgrades, or downgrades each declared tool unless its main package is pinned. Run
``pipx unpin ENVIRONMENT`` to let a later sync update a pinned environment. If you synced with ``--global``, run
``pipx unpin --global ENVIRONMENT``.

For unlocked entries, the backend resolves the package requirements on each run. Locked entries install from the
artifacts in their named PEP 751 files. Under the `pip <https://pip.pypa.io/>`__ backend, a locked entry needs pip
26.1 or newer. Run ``pipx upgrade-shared`` when pipx reports an older one.

pipx restores an existing environment and its exposed resources when a tool fails to install, lacks a required app, or
the sync is interrupted. For an environment that already exists, ``sync`` keeps the installer and venv options recorded
at install time, such as ``--index-url`` or ``--system-site-packages``, the same way ``pipx reinstall`` does, and keeps
the apps, manual pages, and completions of its injected packages exposed. A locked entry installs only what its lock
file lists, so ``sync`` reports an error for an environment with injected packages and leaves it unchanged.

Pass ``--prune`` to uninstall environments absent from the manifest. pipx skips pruning when any declared tool fails
to sync:

.. code-block:: console

    $ pipx manifest sync ./pipx.toml --prune

If pipx cannot remove an environment, it tries the remaining environments and exits with code ``1``. Use
``--output json`` to find the failed removals in :doc:`the error list <../reference/json-output>`.

Without ``--prune``, sync leaves your other pipx environments alone. Pass ``--global`` (not available on Windows) or
``--backend`` after ``sync`` to select the pipx store or the installation backend. pipx reads only the manifest path you
supply on the command line.

**********
 Verify it
**********

.. code-block:: console

    $ pipx list --short

Each declared tool appears at the version its group resolved to, or at its existing version if it was pinned.
