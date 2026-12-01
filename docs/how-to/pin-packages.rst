#############
 Pin packages
#############

Hold an installation at its current version so upgrades skip it until you unpin.

*******
 Pin it
*******

.. code-block:: console

    $ pipx pin black

``pipx upgrade`` and ``pipx upgrade-all`` skip pinned environments, so the app and its dependencies keep their versions
until you unpin. ``pipx reinstall`` refuses a pinned environment, and ``pipx reinstall-all`` reports it as an
error. When only injected packages are pinned, rebuilding the environment reinstalls those packages at their recorded
versions. ``pipx install-all`` also restores pinned injected packages at the versions in the exported metadata.
``pipx install --force`` and ``pipx inject --force`` keep a package pinned, even when they install a different version.

- ``pipx pin PACKAGE`` pins the main package and any injected packages in that environment.
- ``pipx pin PACKAGE --injected-only`` leaves the main package upgradable but pins every injected package.
- ``pipx pin PACKAGE --skip PKG_A PKG_B`` pins injected packages except the listed ones (implies ``--injected-only``).
- ``pipx unpin PACKAGE`` unpins the main package and every pinned injected package in that environment.

``--skip`` matches injected package names regardless of capitalization or whether they use hyphens, underscores, or
periods. For a package injected with ``--with-suffix``, pass either its name or its name with the suffix.

Pinning and unpinning update the environment's metadata. Both work when the environment's Python or the original
wheel is missing, provided pipx can read and update the record.

Pass ``--output json`` to read the changed and skipped packages from a script, or ``--quiet`` to omit confirmations.

.. note::

    pipx pins the main package and injected packages, not individual transitive dependencies. Pinning the main package
    freezes its whole dependency set, because pipx skips ``pip install --upgrade`` for that environment. A package
    injected after ``pipx pin`` starts unpinned, so ``pipx upgrade --include-injected`` still upgrades it; run ``pipx
    pin PACKAGE`` again to pin it too. For how pipx records this metadata, see :doc:`../explanation/how-pipx-works`.

**********
 Verify it
**********

.. code-block:: console

    $ pipx list --pinned

If your listing includes ``black@22``, run ``pipx unpin black@22`` to unpin that environment. Add
``--include-injected`` to list pinned injected packages too.
