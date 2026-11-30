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

pipx records these options and passes them again on ``pipx upgrade`` and ``pipx reinstall``. A ``pipx runpip <venv>
install`` that reinstalls the main package with index options (``--index-url``, ``--extra-index-url``, ``--find-links``,
``--trusted-host``, ``--no-index``, or uv's ``--default-index``, ``--index``, ``--index-strategy``,
``--allow-insecure-host``, ``--keyring-provider``) replaces the recorded ones with them; without index options the
record stays. pipx resolves a relative ``--find-links`` (``-f``) path against the directory you ran ``runpip`` from and
records the absolute path, so after ``pipx runpip my-package install --no-index -f ./wheels my-package`` a later upgrade
or reinstall reads the same ``wheels`` directory from wherever you start it.

Under the `uv <https://github.com/astral-sh/uv>`__ backend, pipx passes ``--index-url`` (``-i``) to uv as
``--default-index``, so it replaces a default index
set through ``UV_DEFAULT_INDEX`` or a ``default = true`` ``[[index]]`` entry. uv still searches indexes added through
``UV_INDEX`` or other ``[[index]]`` entries before it, as it does for its own ``--default-index``.

pipx refuses an empty or whitespace-only index URL before it creates an environment, whether it comes from
``--index-url`` (``-i``) or from ``--index-url``, ``-i``, ``--extra-index-url``, ``--default-index`` or ``--index``
inside ``--pip-args``. An empty value usually means an unset variable, as in ``--index-url "$INDEX_URL"``, and uv reads
it as the default index, so the package would come from `PyPI <https://pypi.org/>`__ instead of your index. Under the uv backend pipx also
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

With the pip backend, pipx runs pip with ``--no-input``. pip's ``auto`` keyring provider does not query keyring in this
mode. pipx defaults ``PIP_KEYRING_PROVIDER`` to ``subprocess``, which calls a ``keyring`` executable on ``PATH`` instead
of importing keyring from the application's isolated environment. An explicitly set ``PIP_KEYRING_PROVIDER`` takes
precedence over this default.

To use this provider:

#. Install the ``keyring`` CLI and the backend your index requires into the **same** environment, using your
   organization's trusted bootstrap source. Complete any backend-specific login or credential setup first. See
   `pip's keyring authentication guide <https://pip.pypa.io/en/stable/topics/authentication/#keyring-support>`_.
#. Put that environment's ``bin`` directory (``Scripts`` on Windows) on ``PATH`` so pip can find ``keyring``. Installing
   keyring only into the Python environment that launches pipx does not make its executable available on ``PATH``.
#. Include the username required by your index in the index URL. pip's subprocess provider requires a username; it
   cannot discover one from the keyring. Use your backend's documented username, which may be a fixed placeholder.

For example, after configuring the CLI and backend, with ``my-user`` replaced by your index's username:

.. code-block:: console

    $ pipx install my-private-package --backend pip --index-url https://my-user@my-index.example.com/simple/
    $ pipx upgrade my-private-package

The recorded index URL is reused for the upgrade, but the ``keyring`` executable and its credentials must still be
available then. If a shell profile sets ``PIP_KEYRING_PROVIDER=auto`` or ``disabled``, change that setting to
``subprocess`` or remove it to use pipx's default. Installing a backend with ``--preinstall`` alone does not configure
the subprocess provider's external CLI.

.. note::

    If you are rebuilding ``PIPX_HOME`` or replacing its Python interpreter, keep the authentication environment
    outside ``PIPX_HOME`` and retain its base interpreter until the rebuild finishes. Otherwise, removing a
    pipx-managed keyring environment can also remove the credentials helper needed to reinstall it. Bootstrap the
    helper from an accessible trusted source before starting the rebuild; the private index cannot supply the helper
    if authentication to that same index is already broken.

These instructions cover pip's subprocess provider. The uv backend ignores ``PIP_*`` variables; configure uv's own
authentication settings or select ``--backend pip``. Certificate verification errors are a separate issue from
keyring authentication; see :doc:`troubleshoot`.

****************
 Install offline
****************

Point pip at a local directory of wheels and stop it reaching the network:

.. code-block:: console

    $ pipx install my-package --pip-args="--no-index --find-links /path/to/wheels"

Pass ``--skip-maintenance`` to keep the bundled pip instead of downloading a shared-library upgrade during the install.

.. warning::

    Under the uv backend, ``pipx run`` translates only a subset of ``--pip-args``: ``--index-url`` (``-i``),
    ``--extra-index-url``, ``--find-links`` (``-f``), ``--trusted-host``, ``--no-binary``, ``--only-binary``,
    ``--pre``, ``--upgrade`` (``-U``), and ``--no-cache-dir``. pipx raises an error for any other flag instead of
    dropping it. A later ``--only-binary=:none:`` or ``--no-binary=:none:`` clears the corresponding restriction.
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
