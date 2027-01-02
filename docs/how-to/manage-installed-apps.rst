######################
 Manage installed apps
######################

List, upgrade, and remove the apps pipx manages, then confirm each change.

**********
 List apps
**********

.. code-block:: console

    $ pipx list

The output shows each package version, its apps, manual pages, shell completions, and the environment paths.
Narrow or reshape it:

- ``pipx list --short`` prints environment names and package versions. Names include any suffix, such as ``black@22``.
- ``pipx list --include-injected`` also lists packages injected into each environment.
- ``pipx list --outdated`` lists environments with an available upgrade.
- ``pipx list --pinned`` lists pinned environments only.

************
 Upgrade one
************

.. code-block:: console

    $ pipx upgrade black

To pick a version for one upgrade, include a constraint such as ``pipx upgrade 'black<26'``. Use ``pipx pin`` to keep
the installed version on later runs.

Name several packages to upgrade them in one run. If one fails, pipx reports it, upgrades the others and exits with
``1``:

.. code-block:: console

    $ pipx upgrade black isort

Add ``--include-injected`` to upgrade injected packages alongside the main app. Pass ``--install`` to install the
package spec when it is missing rather than error.

pipx exposes any apps, manual pages, and shell completions the new version adds, and removes the ones it no longer
ships, so ``pipx list`` and ``PIPX_BIN_DIR`` match the upgraded package. ``upgrade-all`` and ``pipx install --upgrade``
do the same.

When you name the main package in a ``pipx runpip VENV install --upgrade PACKAGE`` command, pipx removes exposed
launchers for commands the new release dropped.

Verify:

.. code-block:: console

    $ pipx list --short

************
 Upgrade all
************

.. code-block:: console

    $ pipx upgrade-all

Use ``--skip PKG ...`` to leave named environments untouched, and ``--include-injected`` to include injected packages.
pipx skips pinned environments; see :doc:`pin-packages`.

pipx upgrades up to eight environments at once and prints their output in environment order, as a one-at-a-time run
would. An app, manual page, or completion that several environments expose ends up with the same environment as in a
one-at-a-time run. A failed environment does not stop the others. `pip <https://pip.pypa.io/>`__ and `uv
<https://github.com/astral-sh/uv>`__ cannot prompt for input, such as index credentials, during any pipx command other
than ``pipx runpip``. Pass ``--verbose`` to upgrade them one at a time.

Ctrl-C, ``SIGTERM``, ``SIGHUP`` or ``SIGQUIT`` stops pipx from starting more upgrades. pipx finishes those already in
progress before it exits, since an interrupted upgrade can leave old and new files in the same environment. Press Ctrl-C again to
stop those too. pipx then reports each environment it stopped mid-upgrade, ``pipx list`` flags it, and the next ``pipx
upgrade-all``, ``pipx upgrade`` or ``pipx reinstall`` of it reinstalls it from its metadata. With ``--verbose`` the
first Ctrl-C already stops the running upgrade.

When an upgrade rebuilds an interrupted environment, it applies the upgrade's index and cooldown settings to the
main package. Add ``--include-injected`` to apply them to unpinned injected packages. A locked environment rebuilds
from its recorded lock file. If reinjection changes the main package version selected with the new settings, pipx
restores the previous environment and reports the conflict.

Verify:

.. code-block:: console

    $ pipx list --outdated

**************
 Uninstall one
**************

.. code-block:: console

    $ pipx uninstall black

pipx deletes the environment and unlinks its apps, manual pages, and shell completions.
If you installed the same package twice with different suffixes, both installations can provide the same manual page or
completion. When removing one takes a link away from the other, pipx names the remaining environment and prints the
:ref:`repair command <repair-environments>` to restore the link.

Verify:

.. code-block:: console

    $ pipx list --short

**************
 Uninstall all
**************

.. code-block:: console

    $ pipx uninstall-all

Record what you have first with ``pipx list --short`` if you plan to reinstall later.

Verify:

.. code-block:: console

    $ pipx list

**************
 Reinstall one
**************

Rebuild an environment from its recorded metadata, keeping the same options as the original install. Reach for it after
a Python upgrade or to repair a broken environment.

.. code-block:: console

    $ pipx reinstall black

Pass ``--python`` to rebuild under another interpreter. ``pipx install --force`` keeps the environment's interpreter
and ignores ``--python``.

Verify:

.. code-block:: console

    $ pipx list --short

**************
 Reinstall all
**************

.. code-block:: console

    $ pipx reinstall-all

Run it after installing a new Python version so every app moves to it. Use ``--python`` to target a specific
interpreter and ``--skip PKG ...`` to exclude environments.

If pipx reports that an older environment has no preinstall history and you never used ``--preinstall`` for it, run
``pipx reinstall --assume-no-preinstalls NAME``. Use ``pipx reinstall-all --assume-no-preinstalls`` when this holds
for every included environment with missing history. pipx still replays any recorded requirements. For an environment
that used preinstalls, :doc:`supply its original requirements in a snapshot </reference/metadata>`.

If a legacy environment would rebuild under a name another environment already uses, pipx reports the collision and
leaves the legacy environment at its current path.

pipx rebuilds up to eight environments at once (fewer on machines with fewer CPUs) and holds back the output of each
until the ones before it finish, so it reads the same as a one-at-a-time run. Resources that several environments
expose, failed environments and credential prompts work as described for ``upgrade-all`` above. Pass ``--verbose`` to
rebuild them one at a time and watch the pip or uv output as it happens.

Ctrl-C, ``SIGTERM``, ``SIGHUP`` or ``SIGQUIT`` stops the rebuilds in progress and restores each of those environments from
its backup. Environments that finished rebuilding keep their new build.

After an abrupt stop, run ``pipx reinstall PACKAGE`` or ``pipx reinstall-all`` to recover the backup and finish
rebuilding. The backup retains the injected packages, their pins and their recorded indexes.

Verify:

.. code-block:: console

    $ pipx list

.. tip::

    To check environments without changing them, or to repair only the broken ones, see :ref:`repair-environments`.
