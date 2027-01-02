#############
 JSON output
#############

Most pipx commands accept ``--output json`` to print a single machine-readable result envelope on stdout instead of
human-readable text. Selecting JSON suppresses pipx's own progress messages and sends whatever `pip
<https://pip.pypa.io>`_ or `uv <https://docs.astral.sh/uv/>`_ print while installing to stderr, so the envelope is the
only thing on stdout. When ``install`` moves to another Python because the package's ``requires-python`` rules out the
default one, pipx says so on stderr as well.

**********
 Envelope
**********

The envelope is a JSON object with these keys (serialized with sorted keys):

.. list-table::
    :header-rows: 1
    :widths: 26 74

    - - Key
      - Value
    - - ``pipx_result_version``
      - Envelope schema version, currently ``"1"``.
    - - ``command``
      - The command tokens as a list, for example ``["install"]`` or ``["cache", "dir"]``.
    - - ``status``
      - ``"success"`` when there are no errors, ``"partial"`` when the run both succeeded somewhere and recorded
        errors, ``"error"`` otherwise.
    - - ``exit_code``
      - The integer process exit code (see :doc:`exit-codes`).
    - - ``data``
      - Command-specific payload object. Its fields depend on the command.
    - - ``errors``
      - List of error objects. Each has ``code``, ``message``, and the optional identity fields ``environment`` and
        ``package``. When ``pip``, ``uv`` or another command pipx runs fails, the ``message`` ends with its error
        output.

.. code-block:: json

    {
      "pipx_result_version": "1",
      "command": ["install"],
      "status": "success",
      "exit_code": 0,
      "data": {},
      "errors": []
    }

Once the arguments parse, a failure on a JSON-enabled command still produces the envelope. That covers an invalid
environment variable such as ``PIPX_COOLDOWN``, a ``--python`` that cannot be resolved, a path or URL where a package
name belongs, and ``--backend uv`` without a ``uv`` executable. The envelope has a ``status`` of ``"error"`` and a
single error whose ``code`` is ``pipx_error``, and pipx exits ``1``. Only argument-parsing errors, such as an unknown
option or a missing argument, print plain text instead: the usage message goes to stderr and pipx exits ``2``.

********************
 Supported commands
********************

``--output json`` is available on: ``install``, ``inject``, ``uninject``, ``expose``, ``unexpose``, ``pin``,
``unpin``, ``upgrade``, ``upgrade-all``, ``upgrade-shared``, ``uninstall``, ``uninstall-all``, ``reinstall``,
``reinstall-all``, ``reset``, ``health``, ``repair``, ``manifest lock``, ``manifest sync``, ``interpreter list``,
``interpreter prune``, ``interpreter upgrade``, ``cache dir``, ``cache purge``, and ``list --outdated``.

The ``upgrade`` and ``upgrade-all`` payloads give each package result a ``suffix`` field. Its value is the recorded
suffix, or an empty string for a package installed without one.

If a package fails, ``upgrade`` and ``upgrade-all`` continue with the others. ``errors`` identifies the environment
with ``package_upgrade_failed``, and ``data.packages`` lists the packages pipx checked or upgraded. The status is
``"partial"`` if at least one package did not fail and ``"error"`` otherwise.

For ``cache purge`` and ``interpreter prune``, ``data.removed`` lists the environments or builds removed from the
cache, including any moved to the trash. If both deletion and the move fail, ``errors`` records ``cache_purge_failed``
for an environment or ``interpreter_prune_failed`` for an interpreter. The status is ``"partial"`` if pipx removed at
least one item and ``"error"`` otherwise.

For ``manifest sync --prune``, ``data.environments`` lists the tools that synced. If a removal fails, ``errors``
identifies the environment with ``environment_uninstall_failed``. The status is ``"partial"`` if pipx synced a tool or
removed another environment, even when every declared tool was pinned. Otherwise the status is ``"error"``.

For ``uninstall`` and ``uninstall-all``, ``data.packages`` lists only the environments that were successfully removed.
An environment whose directory remains on disk is reported in ``errors`` as ``environment_uninstall_failed``, and
``uninstall-all`` continues with the remaining environments. On failure, the status is ``"partial"`` if pipx removed
at least one environment and ``"error"`` otherwise.

For ``reset --yes``, ``data.packages`` lists the environments pipx uninstalled and ``data.removed`` the directories it
cleared. The log directory counts as cleared if only the current log remains. The ``errors`` list includes uninstall
errors and a ``reset_removal_failed`` entry for each directory pipx could not clear. On failure, the status is
``"partial"`` if pipx uninstalled an environment or cleared a directory and ``"error"`` otherwise.

``--output json`` is unavailable on ``install-all``, ``run``, ``exec``, ``runpip``, ``ensurepath``, ``environment``,
``completions``, or ``help``.

***********************
 ``list`` is different
***********************

``pipx list --output json`` without ``--outdated`` does not emit the result envelope; errors still use it. It prints
the installed-package snapshot that ``install-all`` reads back: an object with ``pipx_spec_version`` (currently
``"0.1"``) and a ``venvs`` map of environment name to an object whose ``metadata`` key holds that environment's metadata
(see :doc:`metadata`). ``pipx list --json`` is a legacy alias for the same snapshot. For a self-managed pipx on Unix,
the snapshot gives ``source_interpreter`` as ``null`` once the recorded interpreter no longer leads to the one its
environment runs on, for example a ``python3`` from a bootstrap environment you removed, so ``install-all`` uses the
default Python there.

Recorded uv ``--project`` and ``--config-file`` options must use absolute paths. To use a relative path, pass the option
through ``install-all --pip-args`` so pipx resolves it from the current directory.

.. code-block:: console

    $ pipx list --output json > pipx.json
    $ pipx install-all pipx.json

``--json`` is a legacy alias only on ``list``; every other command uses ``--output json``.
