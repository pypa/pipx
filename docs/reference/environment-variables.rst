#######################
 Environment variables
#######################

pipx reads its settings from optional environment variables. A pipx path variable or ``PIPX_DEFAULT_PYTHON`` containing
only whitespace counts as unset. Run ``pipx environment`` to see the original values and the settings pipx derives from
them.

With ``pipx environment --value VARIABLE`` (or ``-V``), pipx prints the value it computes for a variable that the full
output lists under ``Derived values``: the read-only values below, and the settable paths and flags pipx resolves, such
as ``PIPX_HOME`` and ``PIPX_BIN_DIR``. For any other variable it prints the raw environment value, or an empty line when
the variable is unset, even if pipx applies a default; the tables below list each default. To read what pipx applies
instead:

- for ``PIPX_DEFAULT_BACKEND``, query ``PIPX_RESOLVED_BACKEND``, the backend new environments get;
- for a ``PIPX_GLOBAL_*`` path outside Windows, add ``--global`` and query the name without ``GLOBAL_``, for example
  ``pipx environment --global --value PIPX_BIN_DIR`` (``--global`` does not exist on Windows).

*******************
 Settable variables
*******************

.. list-table::
    :header-rows: 1
    :widths: 34 66

    - - Variable
      - Meaning and default
    - - ``PIPX_HOME``
      - Root directory for pipx virtual environments. Default: ``platformdirs.user_data_path("pipx")`` — Linux
        ``~/.local/share/pipx``, macOS ``~/Library/Application Support/pipx``, Windows ``%LOCALAPPDATA%\pipx\pipx``.
    - - ``PIPX_BIN_DIR``
      - Directory for application entry-point symlinks. Default: ``~/.local/bin``.
    - - ``PIPX_MAN_DIR``
      - Directory for man page symlinks. Default: ``~/.local/share/man``.
    - - ``PIPX_COMPLETION_DIR``
      - Directory for shell completion symlinks. Default: ``~/.local/share``.
    - - ``PIPX_GLOBAL_HOME``
      - Root directory for global (``--global``) virtual environments. Default: ``/opt/pipx``.
    - - ``PIPX_GLOBAL_BIN_DIR``
      - Entry-point directory for global installs. Default: ``/usr/local/bin``.
    - - ``PIPX_GLOBAL_MAN_DIR``
      - Man page directory for global installs. Default: ``/usr/local/share/man``.
    - - ``PIPX_GLOBAL_COMPLETION_DIR``
      - Shell completion directory for global installs. Default: ``/usr/local/share``.
    - - ``PIPX_SHARED_LIBS``
      - Override the shared libraries directory. pipx ignores it with ``--global``. Default: ``$PIPX_HOME/shared``.
    - - ``PIPX_DEFAULT_PYTHON``
      - Python interpreter used when ``--python`` is not passed: a path, a command name on ``PATH`` (``python3.12``),
        or a version (``3.12``) resolved like ``--python``, without downloading an interpreter. Default: the interpreter
        running pipx (``sys.executable``); on Windows,
        unless pipx runs inside a venv, the ``py`` launcher's default Python or ``python`` on ``PATH``.
    - - ``PIPX_DEFAULT_BACKEND``
      - Backend for new venvs, ``pip`` or ``uv``. Default: ``uv`` when `uv <https://docs.astral.sh/uv/>`_ 0.9.17 or
        newer is available, else ``pip``.
    - - ``PIPX_COOLDOWN``
      - Default for ``--cooldown``: ignore index artifacts uploaded fewer than this many days ago, on ``install``,
        ``install-all``, ``inject``, ``upgrade``, ``upgrade-all`` and ``run``. An explicit ``--cooldown`` wins, and
        ``--cooldown 0`` opts a single command out. A locked install ignores it. Default: unset.
    - - ``PIPX_TRUSTED_UIDS``
      - Comma-separated user IDs whose Python interpreters pipx trusts for the ownership check of an installed
        environment. By default pipx accepts interpreters owned by you and by root; a shared interpreter owned by a
        dedicated administrator, such as the owner of a Homebrew installation on a multi-user machine, needs its user
        ID here. Anything but a list of decimal user IDs is rejected when pipx starts. Windows has no ownership check,
        so pipx only validates the value there. Default: unset, so only you and root are trusted.
    - - ``PIPX_FETCH_PYTHON``
      - When to fetch a standalone Python build: ``always``, ``missing``, or ``never``. Leading and trailing
        whitespace is ignored. A blank value selects the default, ``never``.
    - - ``PIPX_FETCH_MISSING_PYTHON``
      - Deprecated alias for ``PIPX_FETCH_PYTHON=missing``. Default: unset.
    - - ``PIPX_DISABLE_SHARED_LIBS_AUTO_UPGRADE``
      - Set to a truthy value to skip automatic shared library upgrades. Default: unset.
    - - ``PIPX_USE_EMOJI``
      - Set to ``1``, ``y``, ``yes``, ``t``, ``true``, or ``on`` (case-insensitive) to force emoji output; any other
        value disables it. Default: enabled when the stderr encoding supports the emoji glyphs.
    - - ``PIPX_MAX_LOGS``
      - Number of command logs to keep in the log directory, counting the current command's; `pip
        <https://pip.pypa.io>`_ and ``uv`` error logs share a separate limit of the same size. ``0`` acts like ``1``.
        pipx keeps the logs of commands still running. Default: ``10``.

.. note::

    pipx falls back to ``USE_EMOJI`` (unprefixed) when ``PIPX_USE_EMOJI`` is unset.

.. note::

    pipx forwards the standard ``PIP_*`` environment variables (for example ``PIP_INDEX_URL``) to ``pip``, except that
    it forces ``PIP_USER=0`` and ``PIP_DISABLE_PIP_VERSION_CHECK=1``, drops ``PIP_TARGET``, and defaults
    ``PIP_KEYRING_PROVIDER`` to ``subprocess``. See :doc:`Troubleshoot <../how-to/troubleshoot>` if ``pip`` behaves
    unexpectedly.

    For package installs and outdated checks, pip runs from the pipx home. Relative locations in installer variables
    such as ``PIP_FIND_LINKS``, ``PIP_CONFIG_FILE`` and ``UV_INDEX`` resolve from the directory where you ran pipx.
    An explicit uv working directory changes that base. uv resolves bare index names against its configuration and the
    caller’s directory. Use absolute paths inside configuration and requirements files.

Legacy fallback home
====================

If a legacy home directory already exists on disk, pipx keeps its virtual environments there instead of the
``PIPX_HOME`` default: ``~/.local/pipx`` on any platform, and ``~\pipx`` on Windows. pipx uses them only when present
and when ``PIPX_HOME`` is unset. See :doc:`Configure paths <../how-to/configure-paths>` to migrate off them.

In a Linux GitHub Actions container running as root with ``HOME=/github/home``, pipx checks whether another account
can change its default home path. If that check fails, pipx uses ``.pipx-github-actions`` in root's account home
(usually ``/root/.pipx-github-actions``). This applies when the standard and legacy homes are absent, no
``PIPX_HOME`` or XDG directory override is set, and the account home passes the permission check.

pipx keeps the logs, caches, and virtual environments there. Apps, man pages, and completions go under the same
directory by default. An explicit destination still takes priority. For example, with ``PIPX_BIN_DIR=/usr/bin``,
``pipx install poetry`` exposes ``/usr/bin/poetry`` while its environment lives under ``/root/.pipx-github-actions``.

On Unix, a pipx installation that manages itself recovers ``PIPX_HOME`` and ``PIPX_DEFAULT_PYTHON`` from its own
virtual environment when those variables are unset, and ``PIPX_BIN_DIR`` when pipx was launched through its exposed
link, so later shells stay attached to the same installation.

A pipx installed with ``--global`` lives in the global home (``PIPX_GLOBAL_HOME``, ``/opt/pipx`` by default) and
recovers only ``PIPX_DEFAULT_PYTHON``: without ``--global`` it uses the per-user defaults, with ``--global`` the global
ones. With a custom ``PIPX_GLOBAL_HOME``, every user who runs that pipx must set it; otherwise pipx treats the global
home as their own ``PIPX_HOME``. pipx recovers
``PIPX_DEFAULT_PYTHON`` only while the recorded interpreter still resolves to the one its environment runs on; it
ignores a record left pointing into a removed bootstrap environment and falls back to its own interpreter.

*******************************
 Derived (read-only) values
*******************************

``pipx environment`` also reports the following values. pipx computes them from the settable variables and the
platform; they are reported, not set.

.. list-table::
    :header-rows: 1
    :widths: 40 60

    - - Value
      - Meaning
    - - ``PIPX_LOCAL_VENVS``
      - Directory holding the per-package virtual environments (``$PIPX_HOME/venvs``).
    - - ``PIPX_LOG_DIR``
      - Directory holding command logs.
    - - ``PIPX_TRASH_DIR``
      - Staging directory for deletions on the same filesystem as the venvs.
    - - ``PIPX_VENV_CACHEDIR``
      - Cache directory for ``pipx run`` environments.
    - - ``PIPX_STANDALONE_PYTHON_CACHEDIR``
      - Cache directory for downloaded standalone Python builds.
    - - ``PIPX_RESOLVED_BACKEND``
      - Backend pipx resolved for new venvs (``pip`` or ``uv``).
    - - ``PIPX_BACKEND_SOURCE``
      - Where the resolved backend came from: ``env``, ``auto-bundled``, ``auto-path``, or ``auto-pip``.
    - - ``PIPX_UV_BINARY``
      - Path to the ``uv`` binary pipx would use, or empty when it finds none.
    - - ``UV_CACHE_DIR``
      - Value of ``UV_CACHE_DIR`` in the environment, passed through to ``uv``.
