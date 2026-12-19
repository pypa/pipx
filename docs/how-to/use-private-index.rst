####################
 Use a private index
####################

Install from a private index, behind a proxy, or offline by forwarding index options to the backend.

******************************
 Set the index for one command
******************************

Pass ``--index-url`` to pipx, or forward `pip <https://pip.pypa.io/>`__ options with ``--pip-args``:

.. code-block:: console

    $ pipx install my-package --index-url https://my-index.example.com/simple/
    $ pipx install my-package --pip-args="--extra-index-url https://my-index.example.com/simple/"

Quote ``--pip-args`` and use an ``=`` sign so pipx passes the whole string through. Add trusted hosts and other pip
flags the same way:

.. code-block:: console

    $ pipx install my-package --pip-args="--index-url https://my-index.example.com/simple/ --trusted-host my-index.example.com"

pipx records these options and passes them again on ``pipx upgrade`` and ``pipx reinstall``. ``--pip-args`` given to a
later ``pipx upgrade``, ``pipx upgrade-all``, ``pipx install --upgrade`` or ``pipx install-all`` replace the other
recorded arguments, but move the package to another index only when they select a new default index (such as
``--index-url`` or uv's ``--default-index``) or pass ``--no-index``. Otherwise pipx keeps the recorded index options
ahead of the new arguments, except any option the command gives again. For example,
``pipx upgrade --pip-args=--no-cache-dir my-package`` still asks your index.

When ``pipx runpip <venv> install`` replaces a managed package, selecting a source replaces the entire set of recorded
index options with those from this command. This includes index URLs, ``--find-links``, ``--no-index``, and uv's
``--project``, ``--directory``, ``--config-file``, and ``--no-config``. Passing only a trusted host, keyring provider, or
uv index strategy updates those settings and keeps the recorded sources.

pipx resolves a relative ``--find-links`` (``-f``) path against the directory you ran ``runpip`` from and records the
absolute path. After ``pipx runpip my-package install --no-index -f ./wheels my-package``, a later upgrade or reinstall
reads the same ``wheels`` directory from wherever you start it.

On upgrades, reinstalls, snapshot restores and update checks, pipx passes authenticated HTTP package and index URLs to
the installer in its environment. pip uses in-process build dependencies when supported. If pip needs to pass an
authenticated URL to another process, use a keyring or ``.netrc``. Use your version control credential helper for
repository URLs and a credential store for uv options outside the package and index URLs.

With pip, ``pipx list --outdated`` and the update check in ``pipx upgrade-all`` use the same proxy, certificate,
timeout, and retry options as the upgrade. If you pass a relative certificate path to ``upgrade-all``, pipx resolves
it from the directory you ran the command in.

pipx rejects empty or whitespace-only paths in ``--pip-args`` before it runs the installer. It also rejects an empty
``--find-links`` path before ``pipx runpip ENVIRONMENT install``. If an older environment has an empty path, commands
such as ``pipx list`` can still read its metadata. Commands that reuse the path for installation or update checks
report the error. Supply valid options with ``pipx upgrade --pip-args`` to replace the recorded options.

Under the `uv <https://github.com/astral-sh/uv>`__ backend, pipx passes ``--index-url`` (``-i``) to uv as
``--default-index``, so it replaces a default index
set through ``UV_DEFAULT_INDEX`` or a ``default = true`` ``[[index]]`` entry. uv still searches indexes added through
``UV_INDEX`` or other ``[[index]]`` entries before it, as it does for its own ``--default-index``.

pipx refuses an empty or whitespace-only index URL before it creates an environment. This applies to
``--index-url`` (``-i``) and to index options inside ``--pip-args`` before the ``--`` separator, including
``--index-url``, ``--pypi-url``, ``-i`` (including ``-qi``), ``--extra-index-url``, ``--default-index`` and ``--index``.

An empty value usually means an unset variable, as in ``--index-url "$INDEX_URL"``. uv reads it as the default index,
so the package would come from `PyPI <https://pypi.org/>`__ instead of your index. With uv, pipx also
refuses an empty index recorded by an earlier install when ``upgrade``, ``reinstall`` or ``install-all`` replays it:

.. code-block:: console

    $ pipx install my-package --pip-args="--index-url=$UNSET_VARIABLE"
    --index-url is empty; pass the index URL or leave the option out

*************************
 Set it for every command
*************************

Under the pip backend, pipx forwards ``PIP_*`` environment variables to every pip invocation, including shared-library
upgrades. Set them in your shell profile or pip's own config file for a permanent default:

.. code-block:: console

    $ export PIP_INDEX_URL=https://my-index.example.com/simple/
    $ export PIP_TRUSTED_HOST=my-index.example.com
    $ pipx install my-private-package

See the `pip configuration docs <https://pip.pypa.io/en/stable/topics/configuration/>`_ for the config-file form. pipx
always sets ``PIP_USER=0`` and drops ``PIP_TARGET`` so packages land in the venv. For the same reason it removes pip's
site-level file, ``pip.conf`` (``pip.ini`` on Windows) in the root of the venv, before it starts pip there: installed
packages can place files in the venv root, so keep your settings in the user or global file. The uv backend ignores
``PIP_*``; use uv's own variables (for example ``UV_INDEX_URL``) or ``--backend pip``.

***************************
 Authenticate with keyring
***************************

For installs with the pip backend, pipx passes ``--no-input``. This makes pip skip keyring when the provider is
``auto``. pipx defaults ``PIP_KEYRING_PROVIDER`` to ``subprocess``, which runs the ``keyring`` executable on ``PATH``.
You can override the default with ``PIP_KEYRING_PROVIDER`` or pass ``--keyring-provider`` through ``--pip-args``.

#. Install ``keyring`` and the backend your index requires in the same environment. Use a trusted source you can
   access before configuring keyring. Complete any login or credential setup your backend requires. See
   `pip's keyring authentication guide <https://pip.pypa.io/en/stable/topics/authentication/#keyring-support>`_.
#. Put that environment's ``bin`` directory (``Scripts`` on Windows) first on ``PATH``. With pip 26.2 or later, use
   `keyring 25.2.1 or later <https://github.com/pypa/pip/blob/26.2.2/src/pip/_internal/network/auth.py#L118-L146>`__.
#. Include your backend's documented username in the index URL if the backend requires one or you use pip older than
   26.2. `pip 26.2 can look up the username through keyring <https://pip.pypa.io/en/stable/news/#v26-2>`__ if the backend
   supplies it.

After configuring keyring and its backend, replace ``my-user`` with your index's username.

.. code-block:: console

    $ pipx install my-private-package --backend pip --index-url https://my-user@my-index.example.com/simple/
    $ pipx upgrade my-private-package

The upgrade reuses the recorded index URL. Keep the ``keyring`` executable on ``PATH`` and its credentials available.
If your shell sets ``PIP_KEYRING_PROVIDER=auto`` or ``disabled``, set it to ``subprocess`` or unset it to use the default.

If the private index does not carry pip itself, add ``--skip-maintenance`` to both commands. This keeps a fresh pipx
store on the bundled pip and skips later shared pip upgrades from that index.

.. note::

    Before rebuilding ``PIPX_HOME``, set up keyring outside it. Use a Python interpreter that will remain available
    after the rebuild. If you plan to remove the interpreter that runs keyring, recreate the keyring environment with
    the replacement interpreter first. Keep its executable on ``PATH`` so pip can authenticate during the rebuild and
    later upgrades.

For uv, see its `keyring provider settings <https://docs.astral.sh/uv/concepts/authentication/http/#keyring-providers>`__.
For certificate verification errors, see :doc:`troubleshoot`.

****************
 Install offline
****************

Point pip at a local directory of wheels and stop it reaching the network:

.. code-block:: console

    $ pipx install my-package --pip-args="--no-index --find-links /path/to/wheels"

Pass ``--skip-maintenance`` to keep the bundled pip instead of downloading a shared-library upgrade during the install.

Shared pip maintenance uses the index and connection settings from ``--pip-args``. Requirements supplied with options
such as ``-r`` and ``--group`` apply to the app's own environment. When passing ``--group`` with pip, include the
absolute path to the project file, for example ``--group /path/to/pyproject.toml:tools``.

.. warning::

    Under the uv backend, ``pipx run`` translates only a subset of ``--pip-args``: ``--index-url`` (``-i``),
    ``--extra-index-url``, ``--find-links`` (``-f``), ``--no-index``, ``--trusted-host``, ``--no-binary``,
    ``--only-binary``, ``--pre``, ``--upgrade`` (``-U``), and ``--no-cache-dir``. pipx raises an error for any other flag instead of
    dropping it. Each index or wheelhouse option takes one location. Repeat the option for additional locations.
    Use ``--backend pip`` for a wheelhouse URL containing a literal comma.
    A later ``--only-binary=:none:`` or ``--no-binary=:none:`` clears the corresponding restriction.
    Other commands pass ``--pip-args`` to ``uv pip install`` unchanged apart from ``--index-url``
    (``-i``), so uv decides which flags it accepts. Use ``--backend pip`` when you need a pip-only flag. See
    :doc:`use-uv-backend`.

**********
 Verify it
**********

.. code-block:: console

    $ pipx list --short

The package installs at the version your index serves. For a private index that pipx must also use for its own shared
libraries, set the ``PIP_*`` variables before the first install.
