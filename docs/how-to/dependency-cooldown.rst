####################
 Dependency cooldown
####################

Skip index artifacts uploaded in the last few days, so maintainers have time to catch and yank a compromised or broken
release before your machine picks it up. Reach for this when you install or upgrade tools from a public index and can
afford to lag the newest version.

*******************
 Set it per command
*******************

``--cooldown DAYS`` works on ``install``, ``install-all``, ``inject``, ``upgrade``, ``upgrade-all`` and ``run``:

.. code-block:: console

    $ pipx install --cooldown 7 httpie

pipx translates one policy for both backends: `pip <https://pip.pypa.io/>`__ receives ``--uploaded-prior-to P7D`` and
`uv <https://github.com/astral-sh/uv>`__ receives ``--exclude-newer P7D``.

When uv runs a local script, pipx requires the script's inline settings to leave package and index upload cutoffs
unset. Remove those cutoffs to use a positive pipx cooldown.

Under the pip backend the cooldown also covers the shared pip that pipx installs or refreshes during the command. A new
shared environment starts from the oldest pip pipx supports, then upgrades only to a release older than the cooldown;
when none is, or the index publishes no upload times, pipx keeps that oldest pip. The metadata value in the table below
does not apply here: only ``--cooldown`` and ``PIPX_COOLDOWN`` do, and ``pipx upgrade-shared`` ignores both.
The update checks in ``pipx upgrade-all`` also apply this shared pip cooldown.

*********************
 Set it for a machine
*********************

Export ``PIPX_COOLDOWN`` so every one of those commands picks it up:

.. code-block:: console

    $ export PIPX_COOLDOWN=7
    $ pipx install httpie
    $ pipx upgrade-all

Put the export in your shell profile to make it stick across sessions. pipx has no configuration file; see
:doc:`Environment variables <../reference/environment-variables>` for the full list.

**********************
 Which value pipx uses
**********************

.. list-table::
    :header-rows: 1
    :widths: 10 30 60

    - - Rank
      - Source
      - Notes
    - - 1
      - ``--cooldown DAYS``
      - Wins over everything. ``--cooldown 0`` opts one command out of a machine-wide setting.
    - - 2
      - ``PIPX_COOLDOWN``
      - Applies to the commands listed above. Outranks whatever an earlier install recorded.
    - - 3
      - ``cooldown_days`` in the environment's metadata
      - The value the environment's last install recorded. See :doc:`Metadata <../reference/metadata>`.

While ``pylock.toml`` pins every version, the installer skips the cooldown. Passing ``--cooldown`` together with
``--lock`` is an error. Locking an existing environment keeps its recorded cooldown so that it applies again if the
lock is removed.

**********
 Verify it
**********

A pipx cooldown and pip's ``--uploaded-prior-to`` both set an upload cutoff. When passing that pip option through
``--pip-args``, use ``--cooldown 0`` to let pip apply the cutoff you supplied.

Read back the variable and the value the environment recorded:

.. code-block:: console

    $ pipx environment --value PIPX_COOLDOWN
    7
    $ pipx list --output json | jq '.venvs.httpie.metadata.main_package.cooldown_days'
    7

An invalid value stops the command before it starts:

.. code-block:: console

    $ PIPX_COOLDOWN=lots pipx install httpie
    PIPX_COOLDOWN must be unset or a non-negative integer, got 'lots'.
