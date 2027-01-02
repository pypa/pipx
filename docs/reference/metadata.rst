##################
 On-disk metadata
##################

pipx has no user configuration file. You configure it only through :doc:`environment variables
<environment-variables>`. Each managed environment has an installation record.

Every environment under ``$PIPX_HOME/venvs/<environment>/`` holds a ``pipx_metadata.json`` file. pipx writes it after
each operation and reads it to drive ``list``, ``upgrade``, ``reinstall``, ``uninstall``, and the rest. pipx rewrites it atomically and may
change its shape between versions. During installer runs, including ``pipx runpip``, pipx keeps a private copy outside the
environment. An interrupted installer leaves that copy available for recovery. Reinstalling or updating an existing
environment requires a readable record. If the record is lost, uninstall and install the package with its original
source and options. An older, interrupted pipx install can leave a record whose origin pipx cannot verify. It needs the
same manual recovery.

pipx masks passwords and tokens in URLs it prints or logs, but keeps credentials in ``package_or_url``, ``pip_args`` and
``preinstall_packages`` here as given,
since ``reinstall`` and ``upgrade`` need them. Those credentials stay in plain text in this file and in the ``pipx list
--json`` snapshot, so prefer a keyring or a ``.netrc`` file over credentials embedded in a URL. pipx writes the file
readable by its owner only, whatever the umask; for a ``--global`` environment that owner is root.

The current schema version is ``0.13`` (``pipx_metadata_version``). pipx migrates older files forward on read.

******************
 Top-level fields
******************

.. list-table::
    :header-rows: 1
    :widths: 30 70

    - - Field
      - Meaning
    - - ``pipx_metadata_version``
      - Schema version string, currently ``"0.13"``.
    - - ``environment``
      - The environment (venv) name, or ``null``.
    - - ``main_package``
      - Package record for the installed application (see below).
    - - ``injected_packages``
      - Map of injected package name to its package record.
    - - ``python_version``
      - Python version the environment was created with, or ``null``.
    - - ``source_interpreter``
      - Path to the interpreter used to create the environment, or ``null``. For an interpreter inside another
        virtual environment, such as an activated bootstrap's ``python3``, pipx records the base interpreter that
        environment's ``pyvenv.cfg`` names, or ``null`` when it names none that exists.
    - - ``venv_args``
      - Extra arguments passed when the venv was created. pipx records only ``--system-site-packages``, and drops
        any other value with a warning when it reads the file.
    - - ``backend``
      - Backend that manages the environment, ``pip`` or ``uv``. pipx reads an unknown value back as ``pip``, with a
        warning.
    - - ``exposure_enabled``
      - Whether pipx currently exposes the environment's apps and man pages on ``PATH``.

*****************
 Package records
*****************

``main_package`` and each entry in ``injected_packages`` share this shape:

.. list-table::
    :header-rows: 1
    :widths: 34 66

    - - Field
      - Meaning
    - - ``package``
      - Canonical package name, or ``null``.
    - - ``package_or_url``
      - The install source as given: a package name, path, or URL.
    - - ``package_version``
      - Resolved installed version. For an inline script, pipx derives the version from the script contents and an
        owner-only key in ``PIPX_HOME/.script-key``. Keep the key when migrating a pipx home to preserve script versions.
    - - ``pip_args``
      - Arguments forwarded to the backend at install time, replayed by later ``upgrade`` and ``reinstall`` runs. pipx
        reads them as `pip <https://pip.pypa.io>`_ does and stores each option under its full name, so it stores a
        clustered ``-qf wheels`` as ``-q -f wheels`` and an abbreviated ``--find-l wheels`` as ``--find-links wheels``.
        It stores a relative path given to a pip option, such as ``--cert ca.pem`` or ``--find-links wheels``, as an
        absolute path, and resolves a relative one already on file against the environment's directory. When a command drops
        an editable install option, it drops that option's value too.

        Options naming a one-shot input or an output location (``-r``/``--requirement``,
        ``--requirements-from-script``, ``--group``, ``--report``, ``--log``, ``--log-file``, ``--local-log``,
        ``--cache-dir``, ``-t``/``--target``, ``--prefix``, ``--root``, ``--user`` and ``--src``) apply only to the command they
        were given on, so pipx neither stores nor replays them. An abbreviation the current pip finds ambiguous but an
        older pip reads as one of these, such as ``--requirem`` before pip added ``--requirements-from-script``, counts
        as that option, and one that could name a source option goes through the replay check below. An abbreviation
        that could also name a flag, such as ``--b`` for ``--break-system-packages``, takes no value, so the option
        after it is read on its own.

        On POSIX, a replay stops with an error before the installer runs when a stored ``-f``/``--find-links``,
        ``-c``/``--constraint``, ``--build-constraint``, ``--cert``, ``--client-cert``, `uv
        <https://docs.astral.sh/uv/>`_'s ``--config-file``, ``--project``, ``--directory``,
        ``--overrides``/``--override`` or ``--excludes``/``--exclude``, or ``file://`` or local-path index URL names a
        path that another account can change. pipx checks the path and its parents for group or world write permission
        and ownership by someone other than you or root. pipx checks each entry's permissions independently because a
        parent with mode ``0700`` only restricts traversal through that directory. On Linux, group write permission
        is allowed when the group is named after you, is your primary group and has no other member, as the per-user
        groups of Debian and Ubuntu do.
        pipx only trusts that list when ``/etc/nsswitch.conf`` lists only ``files`` or ``systemd`` for ``passwd``,
        ``group`` and, when set, ``initgroups``, since a directory service such as LDAP can add members it cannot see,
        and it refuses an entry with an access control list. pipx also asks the system's own group lookup which groups
        every other account gets at login, and refuses the group when any of them gets it, when another account's name
        is not valid UTF-8, or when the locale encoding is not UTF-8 and an account name is not ASCII. That lookup
        includes members systemd adds, except while the systemd user database service is down: glibc then reports
        success without them. A group password set with ``gpasswd`` lets other accounts join the group, so do not set
        one on your own group. On Android, pipx also trusts the ``system`` user and group (ID 1000), which own ``/data``
        and ``/data/data``. A sticky directory can protect an existing entry you or root own. Commands that accept
        ``--pip-args`` can take those options again for a single run. ``pipx list --outdated`` reports the environment
        as failed when a recorded source fails these checks.

        If pipx cannot verify that your group is private on Linux, run ``(umask 022; pipx install PACKAGE)`` so new
        directories are created without group or other write access. For an existing entry you own, run the
        ``chmod g-w,o-w`` command from the error to remove those write permissions.
    - - ``include_dependencies``
      - Whether pipx exposes apps and man pages from all dependencies.
    - - ``include_resources_from``
      - Dependencies whose apps and man pages pipx exposes individually.
    - - ``include_apps``
      - Whether pipx exposes this package's own apps. Always true for ``main_package``.
    - - ``apps`` / ``app_paths``
      - App names and their paths inside the environment.
    - - ``apps_of_dependencies`` / ``app_paths_of_dependencies``
      - Apps contributed by dependencies, and their paths keyed by dependency.
    - - ``man_pages`` / ``man_paths``
      - Man page names and their paths inside the environment.
    - - ``man_pages_of_dependencies`` / ``man_paths_of_dependencies``
      - Man pages contributed by dependencies, and their paths keyed by dependency.
    - - ``completions`` / ``completion_paths``
      - Shell completion names and their paths inside the environment.
    - - ``completions_of_dependencies`` / ``completion_paths_of_dependencies``
      - Completions contributed by dependencies, and their paths keyed by dependency.
    - - ``expected_apps``
      - Apps required after install via ``--app``.
    - - ``lock_file``
      - Path to the ``pylock.toml`` used to install, or ``null``.
    - - ``cooldown_days``
      - Index-artifact cooldown recorded for the install, from ``--cooldown`` or ``PIPX_COOLDOWN``, or ``null``.
    - - ``suffix``
      - Suffix appended to the environment and executable names, or empty.
    - - ``pinned``
      - Whether the package is pinned against upgrades.
    - - ``preinstall_packages``
      - Requirements given to ``pipx install --preinstall``, in the order given. ``reinstall``, ``reinstall-all``,
        ``repair``, ``interpreter upgrade``, ``install-all``, and ``manifest sync`` replay them before installing the main package.
        Use a built wheel at its canonical path for a local source that must be replayed. On POSIX, replay stops
        if another account can change the wheel. Schemas ``0.2`` through ``0.12`` did not record preinstalls.
        If the field is missing and you installed the environment without ``--preinstall``, confirm that with
        ``pipx reinstall --assume-no-preinstalls NAME``. To supply the original requirements for a missing field,
        save ``pipx list --json`` to a file, set the environment's ``main_package.preinstall_packages`` list in it,
        and run ``pipx install-all --force FILE``. Use ``[]`` for an install without preinstalls.

.. note::

    pipx encodes path values as ``{"__type__": "Path", "__Path__": "<path>"}`` so it can round-trip them across
    platforms. The same snapshot, wrapped under ``pipx_spec_version`` and a ``venvs`` map whose entries nest it under a
    ``metadata`` key, is what ``pipx list --output json`` emits and ``pipx install-all`` consumes (see
    :doc:`json-output`).
