############
 Expose apps
############

Control which apps, manual pages, and shell completions an environment links onto your ``PATH``, without rebuilding
it.

************
 Hide an app
************

Use ``unexpose`` when another command with the same name should win, but you want to keep the environment:

.. code-block:: console

    $ pipx unexpose ansible

pipx removes the apps, manual pages, and shell completions recorded for that environment from its global directories.
Upgrade and reinstall keep it hidden, and injected apps stay hidden too.
When scanning those directories, pipx leaves symlinks it cannot resolve in place.

***************
 Restore an app
***************

.. code-block:: console

    $ pipx expose ansible

If a recorded resource path is outside the current environment, for example after moving the pipx home directory,
``pipx expose`` refuses to link the package and ``pipx exec`` refuses to run an app recorded at that path. Reinstall the
package to refresh its metadata.

pipx links each recorded app, manual page, and shell completion that is missing from its target directory, without
rebuilding the environment. Run it on an exposed environment to restore a link you deleted. When a file pipx does not
own already sits at a target path, pipx leaves it in place, links the rest, and exits with ``1``. Move that file away
and run ``pipx expose`` again to link the skipped resource.

pipx skips app names that could shadow the ``pipx`` package or a module in Python's standard library. This includes
platform-specific ``_sysconfigdata_*`` modules and standard-library modules from other supported Python versions.
Run ``pipx expose PACKAGE`` to remove an old link with a refused name that points to the package's app. pipx can also
remove a copy if its ownership record still matches. Check older unrecorded copies and entries in directories other
accounts can modify before removing them yourself.

On POSIX, uninstall and unexpose leave entries owned by another account or in a directory where another account can
replace them. In a sticky directory such as ``/tmp``, pipx can still remove its own entries.

***************************
 Expose a dependency's apps
***************************

pipx does not expose a dependency's apps by default; select them at install time.

``--include-deps`` exposes apps and manual pages from every dependency:

.. code-block:: console

    $ pipx install nox --include-deps

``--include-resources-from PACKAGE`` exposes resources from one dependency; repeat it to select more:

.. code-block:: console

    $ pipx install "nox[tox_to_nox]" --include-resources-from tox

When inspecting a wheel installed on Windows, pipx uses the wheel's installed-file record to find companion files for
its app launchers. For legacy installs without a wheel record, pipx looks beside the launcher by name. Reinstall an
existing environment to refresh the companion paths recorded in its metadata.

pipx records the selection so upgrade and reinstall preserve it. The install fails and rolls back when a selected
package is not a dependency that ships apps, manual pages, or shell completions. Both options also work on
``pipx inject``; see :doc:`inject-packages`.

.. note::

    pipx renamed ``--include-apps-from`` to ``--include-resources-from``, and still reads the old name from metadata
    written by earlier versions.

**********
 Verify it
**********

.. code-block:: console

    $ pipx list

The exposed apps appear under their environment. Run one to confirm it resolves on your ``PATH``.
